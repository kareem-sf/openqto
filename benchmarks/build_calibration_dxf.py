#!/usr/bin/env python3
"""Generates the deterministic MENA Arabic & Edge-Case Calibration DXF with exact mathematical ground truth."""

from __future__ import annotations

import json
import math
from pathlib import Path

import ezdxf


def build_mena_torture_dxf(out_dir: Path) -> tuple[Path, dict]:
    out_dir.mkdir(parents=True, exist_ok=True)
    dxf_path = out_dir / "20_MENA_Arabic_Torture_Villa_GroundTruth.dxf"
    gt_path = out_dir / "20_MENA_Arabic_Torture_Villa_GroundTruth.json"

    doc = ezdxf.new("R2018")
    # Trap 1: Unitless header ($INSUNITS = 0), drawn in Meters (1 unit = 1.0 m)
    doc.header["$INSUNITS"] = 0
    msp = doc.modelspace()

    if "ARAB_SHX" not in doc.styles:
        doc.styles.add("ARAB_SHX", font="xarab.shx")

    for lyr, col in [
        ("S-GRID", 8),
        ("A-WALL-200", 1),
        ("A-OPENINGS", 3),
        ("Layer1", 5),
        ("A-CURVE-ARCH", 6),
        ("A-XCLIP-SLAB", 4),
        ("A-3D-MASS", 2),
        ("A-ANNO-TEXT", 7),
        ("A-ANNO-DIMS", 7),
        ("A-SCHED", 7),
    ]:
        if lyr not in doc.layers:
            doc.layers.add(lyr, color=col)

    # Trap 2: Missing unresolved Xref block via official ezdxf API
    doc.add_xref_def(filename="missing_folder/Site_Survey_2026.dwg", name="XREF_SITE_SURVEY")

    # Structural Grid Axes: A(x=0), B(x=6), C(x=12) and 1(y=0), 2(y=5), 3(y=10)
    for lbl, x in [("A", 0.0), ("B", 6.0), ("C", 12.0)]:
        msp.add_line((x, -2.0), (x, 12.0), dxfattribs={"layer": "S-GRID"})
        msp.add_text(lbl, dxfattribs={"layer": "S-GRID", "height": 0.35, "insert": (x, 12.3)})
    for lbl, y in [("1", 0.0), ("2", 5.0), ("3", 10.0)]:
        msp.add_line((-2.0, y), (14.0, y), dxfattribs={"layer": "S-GRID"})
        msp.add_text(lbl, dxfattribs={"layer": "S-GRID", "height": 0.35, "insert": (-2.4, y)})

    # Trap 3: Double-Line Parallel Exterior Walls (12m x 10m centerline rectangle, wall thickness = 0.20m -> 44.000 m!)
    outer_pts = [(-0.1, -0.1), (12.1, -0.1), (12.1, 10.1), (-0.1, 10.1)]
    inner_pts = [(0.1, 0.1), (11.9, 0.1), (11.9, 9.9), (0.1, 9.9)]
    for i in range(4):
        msp.add_line(outer_pts[i], outer_pts[(i + 1) % 4], dxfattribs={"layer": "A-WALL-200"})
        msp.add_line(inner_pts[i], inner_pts[(i + 1) % 4], dxfattribs={"layer": "A-WALL-200"})

    # Trap 4: Planted partial collinear duplicate segment along bottom outer wall (5.000 m extra overlap!)
    msp.add_line((2.0, -0.1), (7.0, -0.1), dxfattribs={"layer": "A-WALL-200"})

    # Trap 5: Dynamic Block (*U11) pointing via AcDbBlockRepBTag XDATA to canonical block "D1"
    if "AcDbBlockRepBTag" not in doc.appids:
        doc.appids.new("AcDbBlockRepBTag")
    d1_blk = doc.blocks.new(name="D1")
    d1_blk.add_lwpolyline([(0, 0), (1.0, 0), (1.0, 0.2), (0, 0.2)], close=True)
    d1_rec_handle = doc.block_records.get("D1").dxf.handle

    anon_d1 = doc.blocks.new(name="*U11")
    anon_d1.add_lwpolyline([(0, 0), (1.0, 0), (1.0, 0.2), (0, 0.2)], close=True)
    doc.block_records.get("*U11").set_xdata("AcDbBlockRepBTag", [(1005, d1_rec_handle)])

    w1_blk = doc.blocks.new(name="W1")
    w1_blk.add_lwpolyline([(0, 0), (1.5, 0), (1.5, 0.2), (0, 0.2)], close=True)

    v1_blk = doc.blocks.new(name="V1")
    v1_blk.add_lwpolyline([(0, 0), (0.6, 0), (0.6, 0.2), (0, 0.2)], close=True)

    msp.add_blockref("*U11", (3.0, 0.0), dxfattribs={"layer": "A-OPENINGS"})
    msp.add_blockref("*U11", (9.0, 0.0), dxfattribs={"layer": "A-OPENINGS"})
    msp.add_blockref("W1", (3.0, 10.0), dxfattribs={"layer": "A-OPENINGS"})
    msp.add_blockref("W1", (9.0, 10.0), dxfattribs={"layer": "A-OPENINGS"})
    msp.add_blockref("V1", (0.0, 5.0), dxfattribs={"layer": "A-OPENINGS"})

    # Trap 6: Cryptic layer "Layer1" (Room 1 closed 30m2 + duplicate HATCH + Room 2 3mm micro-gap 30m2 + Room 3 150mm broken gap!)
    rm1_pts = [(0.0, 0.0), (6.0, 0.0), (6.0, 5.0), (0.0, 5.0)]
    msp.add_lwpolyline(rm1_pts, close=True, dxfattribs={"layer": "Layer1"})
    hatch = msp.add_hatch(color=5, dxfattribs={"layer": "Layer1"})
    hatch.paths.add_polyline_path(rm1_pts, is_closed=True)

    rm2_microgap = [(6.0, 0.0), (12.0, 0.0), (12.0, 5.0), (6.0, 5.0), (6.0, 0.003)]
    msp.add_lwpolyline(rm2_microgap, close=False, dxfattribs={"layer": "Layer1"})

    rm3_broken = [(0.0, 5.0), (6.0, 5.0), (6.0, 10.0), (0.0, 10.0), (0.0, 5.150)]
    msp.add_lwpolyline(rm3_broken, close=False, dxfattribs={"layer": "Layer1"})

    # Trap 7: Semicircular Arch Curve (radius = 2.000 m -> exact arc length = pi * 2.0 = 6.2832 m)
    msp.add_arc(center=(9.0, 7.5), radius=2.0, start_angle=0.0, end_angle=180.0, dxfattribs={"layer": "A-CURVE-ARCH"})

    # Trap 8: Non-uniformly scaled block (2.0 x 1.5 applied to a 2m x 2m square = 4.0m x 3.0m = 12.000 m2!)
    slab_blk = doc.blocks.new(name="MODULAR_SLAB_2X2")
    slab_blk.add_lwpolyline([(0, 0), (2.0, 0), (2.0, 2.0), (0, 2.0)], close=True, dxfattribs={"layer": "0"})
    msp.add_blockref(
        "MODULAR_SLAB_2X2",
        (6.5, 5.5),
        dxfattribs={"layer": "A-XCLIP-SLAB", "xscale": 2.0, "yscale": 1.5, "zscale": 1.0},
    )

    # Trap 9: 3DSOLID ACIS entity
    solid = msp.add_3dsolid(dxfattribs={"layer": "A-3D-MASS"})
    solid.acis = ["700 0 1 0", "body $1 -1 $-1 $-1 $-1 #", "End-of-ACIS-data"]

    # Trap 10: Arabic encodings (UTF-8, cp1256 Mojibake, reversed visual RTL, and Spot Levels +0.20 / +3.60 -> H=3.40m)
    msp.add_text("غرفة استقبال 101", dxfattribs={"layer": "A-ANNO-TEXT", "height": 0.25, "insert": (2.0, 2.5)})
    cp1256_mojibake = "مطبخ رئيسي 102".encode("cp1256").decode("latin-1")
    msp.add_text(cp1256_mojibake, dxfattribs={"layer": "A-ANNO-TEXT", "height": 0.25, "insert": (8.0, 2.5)})
    msp.add_text("103 مون ةفرغ", dxfattribs={"layer": "A-ANNO-TEXT", "height": 0.25, "insert": (2.0, 7.5)})
    msp.add_text("FFL +0.20", dxfattribs={"layer": "A-ANNO-TEXT", "height": 0.22, "insert": (1.0, 1.0)})
    msp.add_text("TOS +3.60", dxfattribs={"layer": "A-ANNO-TEXT", "height": 0.22, "insert": (1.0, 1.6)})
    msp.add_text("GROUND FLOOR PLAN", dxfattribs={"layer": "A-ANNO-TEXT", "height": 0.40, "insert": (3.0, -1.5)})

    # Trap 11: Hand-drawn CAD Door & Window Schedule Table (LINE grid + TEXT cells)
    tx_cols = [16.0, 18.0, 20.5, 23.0]
    ty_rows = [8.0, 7.0, 6.0, 5.0, 4.0]
    msp.add_text("DOOR & WINDOW SCHEDULE", dxfattribs={"layer": "A-SCHED", "height": 0.28, "insert": (16.5, 8.3)})
    for y in ty_rows:
        msp.add_line((tx_cols[0], y), (tx_cols[-1], y), dxfattribs={"layer": "A-SCHED"})
    for x in tx_cols:
        msp.add_line((x, ty_rows[-1]), (x, ty_rows[0]), dxfattribs={"layer": "A-SCHED"})

    sched_data = [
        ["MARK", "WIDTH (m)", "HEIGHT (m)"],
        ["D1", "1.00", "2.20"],
        ["W1", "1.50", "1.20"],
        ["V1", "0.60", "0.60"],
    ]
    for r_i, row_vals in enumerate(sched_data):
        yc = (ty_rows[r_i] + ty_rows[r_i + 1]) * 0.5
        for c_i, val in enumerate(row_vals):
            xc = (tx_cols[c_i] + tx_cols[c_i + 1]) * 0.5 - 0.3
            msp.add_text(val, dxfattribs={"layer": "A-SCHED", "height": 0.20, "insert": (xc, yc)})

    # Trap 12: Overridden Fake-Scale DIMENSION (actual distance 6.0m, overridden text "12.00")
    dim = msp.add_linear_dim(base=(3.0, -0.8), p1=(0.0, 0.0), p2=(6.0, 0.0), text="12.00", dxfattribs={"layer": "A-ANNO-DIMS"})
    dim.render()

    doc.saveas(str(dxf_path))

    ground_truth = {
        "file": str(dxf_path),
        "unit_scale_to_m": 1.0,
        "storey_height_m": 3.40,
        "expected_defects": [
            "UNITLESS_DRAWING",
            "MISSING_XREF",
            "OVERLAPPING_COLLINEAR_SEGMENTS",
            "OPEN_POLYLINE_GAP",
            "HATCH_BOUNDARY_DUPLICATE",
            "UNSUPPORTED_ACIS_3DSOLID",
            "DIMENSION_SCALE_MISMATCH",
            "NON_UNIFORM_OR_MIRRORED_BLOCKS",
        ],
        "expected_quantities": {
            "wall_centerline_length_m": 44.000,
            "wall_gross_area_m2": 149.600,
            "wall_net_area_pomi_m2": 141.600,
            "wall_net_area_exact_m2": 141.240,
            "openings_total_count": 5,
            "layer1_healed_floor_area_m2": 60.000,
            "arch_curve_length_m": round(math.pi * 2.0, 4),
            "non_uniform_slab_area_m2": 12.000,
        },
    }
    gt_path.write_text(json.dumps(ground_truth, indent=2), encoding="utf-8")
    return dxf_path, ground_truth


if __name__ == "__main__":
    p, gt = build_mena_torture_dxf(Path("benchmarks/corpus/calibrated"))
    print("Generated calibration DXF:", p)
