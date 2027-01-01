"""Unified IFC (IFC2x3, IFC4, IFC4.3 & Federated Models) Adapter with 3D BRep Mesh QTO & Qto_* Cross-Audit."""

from __future__ import annotations

import json
import math
import os
import tempfile
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from .. import __version__
from .._geom_compat import STRtree, box
from ..models import (
    CanonicalInspection,
    DefectItem,
    DrawingIntelligence,
    LayerOrClassProfile,
    RoomZoneItem,
    SpotLevelItem,
    ViewCluster,
)
from ._ifc_step_fallback import parse_ifc_step_file_full
from .base import BaseQTOAdapter, compute_sha256, resolve_private_cache_dir

_FORCE_PURE_IFC = os.environ.get("OPENQTO_FORCE_PURE_IFC", "").strip().lower() in ("1", "true", "yes")
HAS_IFCOPENSHELL = False
if not _FORCE_PURE_IFC:
    try:
        import ifcopenshell  # type: ignore[import-not-found]
        import ifcopenshell.geom  # type: ignore[import-not-found]
        import ifcopenshell.util.element as ifc_elem  # type: ignore[import-not-found]
        import ifcopenshell.util.placement as ifc_placement  # type: ignore[import-not-found]
        import ifcopenshell.util.unit as ifc_unit  # type: ignore[import-not-found]

        HAS_IFCOPENSHELL = True
    except ImportError:
        HAS_IFCOPENSHELL = False

SKIP_IFC_CLASSES = (
    "IfcOpeningElement",
    "IfcSpace",
    "IfcSpatialStructureElement",
    "IfcBuilding",
    "IfcBuildingStorey",
    "IfcSite",
    "IfcProject",
    "IfcAnnotation",
    "IfcGrid",
    "IfcVirtualElement",
)

_CACHE_SCHEMA_VERSION = 3

_MEM_IFC_CACHE: dict[str, dict[str, Any]] = {}


@dataclass
class ExtractedIFCElement:
    global_id: str
    ifc_class: str
    type_name: str
    class_type_key: str
    name: str
    storey: str
    storey_elevation_m: float | None
    source_file: str
    net_volume_m3: float
    net_area_m2: float
    total_surface_area_m2: float
    length_m: float
    width_or_thk_m: float
    height_m: float
    bbox_3d_m: list[float]
    verts_2d: list[tuple[float, float]] = field(default_factory=list)
    qto_pset_values: dict[str, float] = field(default_factory=dict)
    has_qto_pset: bool = False
    has_geometry: bool = False
    gross_weight_kg: float = 0.0
    extraction_backend: str = "ifcopenshell"
    is_aggregate_parent: bool = False
    openings: list[dict[str, Any]] = field(default_factory=list)


def _convex_hull_2d(points: np.ndarray) -> np.ndarray:
    """Andrew's monotone chain 2D convex hull in pure NumPy/Python."""
    if len(points) <= 2:
        return points
    # Round slightly to deduplicate coincident projected points cleanly
    rounded = np.unique(np.round(points, 6), axis=0)
    if len(rounded) <= 2:
        return rounded
    pts = [(float(p[0]), float(p[1])) for p in rounded]
    pts.sort()

    def _cross(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float]] = []
    for p in pts:
        while len(lower) >= 2 and _cross(lower[-2], lower[-1], p) <= 1e-12:
            lower.pop()
        lower.append(p)
    upper: list[tuple[float, float]] = []
    for p in reversed(pts):
        while len(upper) >= 2 and _cross(upper[-2], upper[-1], p) <= 1e-12:
            upper.pop()
        upper.append(p)
    hull = lower[:-1] + upper[:-1]
    if len(hull) < 3:
        return rounded
    return np.asarray(hull, dtype=np.float64)


def _min_area_obb_2d(pts_2d: np.ndarray) -> tuple[float, float, list[tuple[float, float]]]:
    """Computes minimum-area 2D oriented bounding box via convex-hull edge projections."""
    if len(pts_2d) == 0:
        return 0.0, 0.0, []
    pmin = pts_2d.min(axis=0)
    pmax = pts_2d.max(axis=0)
    dx = float(pmax[0] - pmin[0])
    dy = float(pmax[1] - pmin[1])
    aabb_corners = [
        (round(float(pmin[0]), 3), round(float(pmin[1]), 3)),
        (round(float(pmax[0]), 3), round(float(pmin[1]), 3)),
        (round(float(pmax[0]), 3), round(float(pmax[1]), 3)),
        (round(float(pmin[0]), 3), round(float(pmax[1]), 3)),
    ]
    if len(pts_2d) < 3 or (dx <= 1e-9 and dy <= 1e-9):
        return max(dx, dy), min(dx, dy), aabb_corners

    hull = _convex_hull_2d(pts_2d)
    if len(hull) < 3:
        return max(dx, dy), min(dx, dy), aabb_corners

    best_area = float("inf")
    best_spans = (max(dx, dy), min(dx, dy))
    best_corners = aabb_corners

    edges = np.roll(hull, -1, axis=0) - hull
    edge_lens = np.hypot(edges[:, 0], edges[:, 1])
    for i in range(len(hull)):
        elen = float(edge_lens[i])
        if elen <= 1e-12:
            continue
        ux = float(edges[i, 0]) / elen
        uy = float(edges[i, 1]) / elen
        vx, vy = -uy, ux
        pu = hull[:, 0] * ux + hull[:, 1] * uy
        pv = hull[:, 0] * vx + hull[:, 1] * vy
        u0, u1 = float(pu.min()), float(pu.max())
        v0, v1 = float(pv.min()), float(pv.max())
        w = u1 - u0
        h = v1 - v0
        area = w * h
        if area < best_area:
            best_area = area
            best_spans = (max(w, h), min(w, h))
            best_corners = [
                (round(u0 * ux + v0 * vx, 3), round(u0 * uy + v0 * vy, 3)),
                (round(u1 * ux + v0 * vx, 3), round(u1 * uy + v0 * vy, 3)),
                (round(u1 * ux + v1 * vx, 3), round(u1 * uy + v1 * vy, 3)),
                (round(u0 * ux + v1 * vx, 3), round(u0 * uy + v1 * vy, 3)),
            ]

    return best_spans[0], best_spans[1], best_corners


def _vertical_smooth_side_area(
    v: np.ndarray,
    f: np.ndarray,
    normals: np.ndarray,
    tri_areas: np.ndarray,
    valid_mask: np.ndarray,
    net_volume: float,
    dz: float,
    span_major: float,
    span_minor: float,
) -> tuple[float, float, float]:
    """Computes one-sided vertical face area for straight, L-shaped, U-shaped, and curved walls/panels.

    Returns (net_area_m2, estimated_thickness_m, dominant_normal_share).
    """
    vert_mask = valid_mask & (np.abs(normals[:, 2]) <= 0.45)
    vert_idxs = np.flatnonzero(vert_mask)
    if len(vert_idxs) == 0:
        return span_major * dz, span_minor, 1.0

    v_area_tot = float(tri_areas[vert_idxs].sum())
    est_side0 = 0.5 * v_area_tot
    est_thk = (net_volume / est_side0) if (net_volume > 1e-6 and est_side0 > 1e-6) else 0.0

    # Weld coincident vertices at 0.1 mm tolerance so unwelded BRep/TriangulatedFaceSet meshes share edges
    weld_map: dict[tuple[int, int, int], int] = {}
    v_to_w: dict[int, int] = {}
    for ti in vert_idxs:
        for vi_raw in f[ti]:
            vi = int(vi_raw)
            if vi not in v_to_w:
                wk = (round(float(v[vi, 0]) * 10000), round(float(v[vi, 1]) * 10000), round(float(v[vi, 2]) * 10000))
                wid = weld_map.get(wk)
                if wid is None:
                    wid = len(weld_map)
                    weld_map[wk] = wid
                v_to_w[vi] = wid

    edge_to_tris: dict[tuple[int, int], list[int]] = {}
    for local_i, ti in enumerate(vert_idxs):
        w0 = v_to_w[int(f[ti, 0])]
        w1 = v_to_w[int(f[ti, 1])]
        w2 = v_to_w[int(f[ti, 2])]
        for a_w, b_w in ((w0, w1), (w1, w2), (w2, w0)):
            if a_w == b_w:
                continue
            ek = (a_w, b_w) if a_w < b_w else (b_w, a_w)
            edge_to_tris.setdefault(ek, []).append(local_i)

    parent = list(range(len(vert_idxs)))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for tlist in edge_to_tris.values():
        if len(tlist) < 2:
            continue
        first = tlist[0]
        n_first = normals[vert_idxs[first]]
        for other in tlist[1:]:
            if float(np.dot(n_first, normals[vert_idxs[other]])) > 0.75:
                ra, rb = _find(first), _find(other)
                if ra != rb:
                    parent[rb] = ra

    patches: dict[int, list[int]] = defaultdict(list)
    for local_i in range(len(vert_idxs)):
        patches[_find(local_i)].append(int(vert_idxs[local_i]))

    patch_stats: list[tuple[float, float, np.ndarray, list[int]]] = []
    for tlist in patches.values():
        t_arr = np.asarray(tlist, dtype=np.int32)
        pa = float(tri_areas[t_arr].sum())
        zv = v[f[t_arr].ravel(), 2]
        z_span = float(zv.max() - zv.min()) if len(zv) else dz
        pw = pa / max(z_span, 1e-4)
        p_nvec = (tri_areas[t_arr, None] * normals[t_arr]).sum(axis=0)
        p_nnorm = float(np.linalg.norm(p_nvec))
        pn = (p_nvec / p_nnorm) if p_nnorm > 1e-12 else normals[tlist[0]]
        patch_stats.append((pa, pw, pn, tlist))

    # Pass 1: exclude straight end-caps & opening jambs to recover accurate wall thickness
    large_normals = [pn for _, pw, pn, _ in patch_stats if est_thk > 1e-4 and pw > est_thk * 2.0]
    if est_thk > 1e-4:
        p1_area = sum(pa for pa, pw, _, _ in patch_stats if pw > est_thk * 1.35)
        if p1_area > 1e-6 and net_volume > 1e-6:
            est_thk = net_volume / (0.5 * p1_area)
            large_normals = [pn for _, pw, pn, _ in patch_stats if pw > est_thk * 2.0]

    # Pass 2: exclude straight & 45-deg mitered end-caps / jambs while keeping large & aligned faces
    side_tris: list[int] = []
    side_area = 0.0
    for pa, pw, pn, tlist in patch_stats:
        if est_thk > 1e-4:
            if pw <= est_thk * 1.25:
                continue
            if pw <= est_thk * 1.68 and large_normals and not any(abs(float(np.dot(pn, ln))) > 0.96 for ln in large_normals):
                continue
        side_area += pa
        side_tris.extend(tlist)

    if side_area <= 1e-6 or not side_tris:
        # Degenerate pillar-like wall where every face is narrow: use dominant horizontal normal pair
        h_mag = np.hypot(normals[vert_idxs, 0], normals[vert_idxs, 1])
        ok = h_mag > 1e-6
        if np.any(ok):
            vi_ok = vert_idxs[ok]
            h_n = normals[vi_ok, :2] / h_mag[ok, None]
            va = tri_areas[vi_ok]
            ang2 = 2.0 * np.arctan2(h_n[:, 1], h_n[:, 0])
            dom_t = 0.5 * math.atan2(float(np.sum(va * np.sin(ang2))), float(np.sum(va * np.cos(ang2))))
            dom_n = np.array([math.cos(dom_t), math.sin(dom_t)])
            aligned = np.abs(h_n @ dom_n) > 0.72
            main_a = float(va[aligned].sum())
            net_a = 0.5 * main_a if main_a > 1e-6 else 0.5 * v_area_tot
        else:
            net_a = 0.5 * v_area_tot
        thk = (net_volume / net_a) if (net_volume > 1e-6 and net_a > 1e-6) else span_minor
        return net_a, thk, 1.0

    # Measure how straight vs multi-directional/curved the kept side faces are
    s_arr = np.asarray(side_tris, dtype=np.int32)
    h_mag_s = np.hypot(normals[s_arr, 0], normals[s_arr, 1])
    ok_s = h_mag_s > 1e-6
    dom_share = 1.0
    if np.any(ok_s):
        s_ok = s_arr[ok_s]
        h_ns = normals[s_ok, :2] / h_mag_s[ok_s, None]
        vas = tri_areas[s_ok]
        ang2 = 2.0 * np.arctan2(h_ns[:, 1], h_ns[:, 0])
        dom_t = 0.5 * math.atan2(float(np.sum(vas * np.sin(ang2))), float(np.sum(vas * np.cos(ang2))))
        dom_n = np.array([math.cos(dom_t), math.sin(dom_t)])
        dom_area = float(vas[np.abs(h_ns @ dom_n) > 0.85].sum())
        dom_share = dom_area / max(side_area, 1e-9)

    net_area = 0.5 * side_area
    refined_thk = (net_volume / net_area) if (net_volume > 1e-6 and net_area > 1e-6) else span_minor
    return net_area, refined_thk, dom_share


def _compute_mesh_quantities(
    verts_flat: Sequence[float],
    faces_flat: Sequence[int],
    ifc_class: str,
    *,
    preferred_axis: tuple[float, float, float] | None = None,
) -> dict[str, Any]:
    """Computes exact 3D BRep triangulated mesh net volume, semantic net face area, and OBB dimensions."""
    if not verts_flat or not faces_flat:
        return {
            "volume": 0.0,
            "net_area": 0.0,
            "surface_area": 0.0,
            "length": 0.0,
            "thickness": 0.0,
            "height": 0.0,
            "bbox": [0.0] * 6,
            "footprint_pts": [],
        }

    v = np.asarray(verts_flat, dtype=np.float64).reshape((-1, 3))
    f = np.asarray(faces_flat, dtype=np.int32).reshape((-1, 3))

    min_pt = v.min(axis=0)
    max_pt = v.max(axis=0)
    bbox = [
        round(float(min_pt[0]), 4),
        round(float(min_pt[1]), 4),
        round(float(min_pt[2]), 4),
        round(float(max_pt[0]), 4),
        round(float(max_pt[1]), 4),
        round(float(max_pt[2]), 4),
    ]
    dz = max(0.0, float(max_pt[2] - min_pt[2]))

    v0 = v[f[:, 0]]
    v1 = v[f[:, 1]]
    v2 = v[f[:, 2]]

    cross = np.cross(v1 - v0, v2 - v0)
    tri_norms = np.linalg.norm(cross, axis=1)
    tri_areas = 0.5 * tri_norms
    total_surface = float(tri_areas.sum())

    # Origin-shifted signed volume for float64 stability at geodetic/UTM coordinates
    v0_rel = v0 - v[0]
    signed_vol = float(np.einsum("ij,ij->i", v0_rel, cross).sum()) / 6.0
    net_volume = abs(signed_vol)

    valid_mask = tri_norms > 1e-12
    normals = np.zeros_like(cross)
    normals[valid_mask] = cross[valid_mask] / tri_norms[valid_mask, None]
    out_normals = -normals if signed_vol < 0.0 else normals

    xy = v[:, :2]
    span_major, span_minor, b_pts = _min_area_obb_2d(xy)

    # 3D PCA axes for linear & oriented elements
    xyz_mean = v.mean(axis=0)
    xyz_centered = v - xyz_mean
    if len(v) >= 3:
        cov3 = np.cov(xyz_centered, rowvar=False)
        ev3, evec3 = np.linalg.eigh(cov3)
        ord3 = np.argsort(ev3)[::-1]
        evec3 = evec3[:, ord3]
        p3 = xyz_centered @ evec3
        spans3 = p3.max(axis=0) - p3.min(axis=0)
        axis0 = evec3[:, 0]
    else:
        evec3 = np.eye(3)
        spans3 = np.array([max(span_major, dz), span_minor, min(span_minor, dz)], dtype=np.float64)
        axis0 = np.array([0.0, 0.0, 1.0], dtype=np.float64)

    cls_low = ifc_class.lower()

    if any(k in cls_low for k in ("slab", "roof", "footing", "ramp", "landing", "pavement", "course", "surfacefeature", "kerb")):
        up_mask = valid_mask & (out_normals[:, 2] > 0.45)
        down_mask = valid_mask & (out_normals[:, 2] < -0.45)
        up_area = float(tri_areas[up_mask].sum())
        down_area = float(tri_areas[down_mask].sum())
        net_area = max(up_area, down_area) if max(up_area, down_area) > 1e-6 else total_surface * 0.5
        length_m = float(spans3[0]) if "kerb" in cls_low else span_major
        thickness_m = dz
        height_m = dz
    elif any(k in cls_low for k in ("plate", "covering", "sign", "shadingdevice")):
        horiz_mask = valid_mask & (np.abs(out_normals[:, 2]) > 0.45)
        vert_mask = valid_mask & (np.abs(out_normals[:, 2]) <= 0.45)
        horiz_area = float(tri_areas[horiz_mask].sum())
        vert_area = float(tri_areas[vert_mask].sum())
        if "sign" in cls_low:
            # Planar sign: dominant face orientation side area (0.5 * max_orientation_area)
            v_idx = np.flatnonzero(valid_mask)
            best_orient = 0.0
            if len(v_idx) > 0:
                vn = out_normals[v_idx]
                va = tri_areas[v_idx]
                # Evaluate distinct rounded normal directions to find the dominant planar orientation
                checked: list[np.ndarray] = []
                for idx_r in np.argsort(va)[::-1][:48]:
                    cand = vn[idx_r]
                    if any(abs(float(np.dot(cand, prev))) > 0.98 for prev in checked):
                        continue
                    checked.append(cand)
                    aligned_area = float(va[np.abs(vn @ cand) > 0.72].sum())
                    best_orient = max(best_orient, aligned_area)
            net_area = 0.5 * best_orient if best_orient > 1e-6 else 0.5 * total_surface
            length_m = float(spans3[0])
            thickness_m = float(spans3[2])
            height_m = dz
        elif vert_area > horiz_area:
            net_area, thk_est, dom_share = _vertical_smooth_side_area(
                v, f, out_normals, tri_areas, valid_mask, net_volume, dz, span_major, span_minor
            )
            is_non_straight = dz > 1e-4 and (dom_share < 0.85 or (thk_est > 1e-4 and span_minor > thk_est * 1.8))
            length_m = (net_area / dz) if is_non_straight else span_major
            thickness_m = thk_est if (is_non_straight or (0 < thk_est <= span_minor * 1.05)) else span_minor
            height_m = dz
        else:
            up_area = float(tri_areas[valid_mask & (out_normals[:, 2] > 0.45)].sum())
            down_area = float(tri_areas[valid_mask & (out_normals[:, 2] < -0.45)].sum())
            net_area = max(up_area, down_area) if max(up_area, down_area) > 1e-6 else total_surface * 0.5
            length_m = span_major
            thickness_m = dz
            height_m = dz
    elif any(k in cls_low for k in ("wall", "curtainwall")):
        net_area, thk_est, dom_share = _vertical_smooth_side_area(
            v, f, out_normals, tri_areas, valid_mask, net_volume, dz, span_major, span_minor
        )
        is_non_straight = dz > 1e-4 and (dom_share < 0.85 or (thk_est > 1e-4 and span_minor > thk_est * 1.8))
        length_m = (net_area / dz) if is_non_straight else span_major
        thickness_m = thk_est if (is_non_straight or (0 < thk_est <= span_minor * 1.05)) else span_minor
        height_m = dz
    elif any(k in cls_low for k in ("window", "door")):
        horiz_mag = np.hypot(out_normals[:, 0], out_normals[:, 1])
        vert_face_mask = valid_mask & (np.abs(out_normals[:, 2]) < 0.5) & (horiz_mag > 0.7)
        if np.any(vert_face_mask):
            h_normals = out_normals[vert_face_mask, :2] / horiz_mag[vert_face_mask, None]
            v_areas = tri_areas[vert_face_mask]
            angles2 = 2.0 * np.arctan2(h_normals[:, 1], h_normals[:, 0])
            wx = float(np.sum(v_areas * np.cos(angles2)))
            wy = float(np.sum(v_areas * np.sin(angles2)))
            dom_theta = 0.5 * math.atan2(wy, wx)
            dom_n = np.array([math.cos(dom_theta), math.sin(dom_theta)])
            alignment = np.abs(h_normals @ dom_n)
            main_faces_area = float(v_areas[alignment > 0.72].sum())
            net_area = 0.5 * main_faces_area if main_faces_area > 1e-6 else 0.5 * float(v_areas.sum())
        else:
            net_area = span_major * dz
        length_m = span_major
        thickness_m = span_minor
        height_m = dz
    elif any(k in cls_low for k in ("column", "pile")):
        # Vertical columns/piles use vertical height dz; inclined ones use 3D PCA primary axis
        length_m = dz if abs(float(axis0[2])) >= 0.90 else float(spans3[0])
        thickness_m = span_major
        height_m = dz
        net_area = total_surface
    elif any(
        k in cls_low
        for k in (
            "pipe",
            "duct",
            "flowsegment",
            "flowfitting",
            "distributionflow",
            "conduit",
            "cable",
            "beam",
            "member",
            "railing",
            "rail",
            "track",
        )
    ):
        if preferred_axis is not None:
            pa = np.asarray(preferred_axis, dtype=np.float64)
            pan = float(np.linalg.norm(pa))
            cand_axis = (pa / pan) if pan > 1e-9 else axis0
            cand_proj = xyz_centered @ cand_axis
            cand_len = float(cand_proj.max() - cand_proj.min())
            is_mep_flow = any(k in cls_low for k in ("pipe", "duct", "flowsegment", "conduit"))
            # For vertically-extruded horizontal beams (plan footprint extruded by beam depth),
            # extrude_axis is vertical Z while the true span lies along axis0!
            if not is_mep_flow and abs(float(cand_axis[2])) >= 0.70 and float(spans3[0]) > cand_len * 1.25:
                flow_axis = axis0
            else:
                flow_axis = cand_axis
        else:
            flow_axis = axis0

        proj_ax = xyz_centered @ flow_axis
        length_m = float(proj_ax.max() - proj_ax.min())

        # Construct orthonormal cross-section basis (u_cs, v_cs) perpendicular to flow_axis
        ref = np.array([1.0, 0.0, 0.0]) if abs(float(flow_axis[0])) < 0.9 else np.array([0.0, 1.0, 0.0])
        u_cs = ref - float(np.dot(ref, flow_axis)) * flow_axis
        u_cs = u_cs / max(float(np.linalg.norm(u_cs)), 1e-12)
        v_cs = np.cross(flow_axis, u_cs)
        cs_2d = np.column_stack((xyz_centered @ u_cs, xyz_centered @ v_cs))
        cs_major, cs_minor, _ = _min_area_obb_2d(cs_2d)
        thickness_m = cs_major
        height_m = cs_minor

        if any(k in cls_low for k in ("pipe", "duct", "flowsegment", "conduit")):
            # Exclude end-cap faces perpendicular to primary flow axis and inner hollow bore
            lat_mask = valid_mask & (np.abs(out_normals @ flow_axis) <= 0.85)
            if np.any(lat_mask):
                tri_c = (v0[lat_mask] + v1[lat_mask] + v2[lat_mask]) / 3.0
                rel = tri_c - xyz_mean
                radial = rel - np.outer(rel @ flow_axis, flow_axis)
                lat_norms = out_normals[lat_mask]
                lat_areas = tri_areas[lat_mask]
                rad_dot = np.einsum("ij,ij->i", radial, lat_norms)
                out_m = rad_dot >= -1e-6
                in_m = ~out_m
                out_area = float(lat_areas[out_m].sum())
                in_area = float(lat_areas[in_m].sum())
                if in_area > 1e-6:
                    # True hollow inner bore has inward normals cancelling around 360 deg (norm_ratio < 0.40)
                    in_n_sum = (lat_areas[in_m, None] * lat_norms[in_m]).sum(axis=0)
                    norm_ratio = float(np.linalg.norm(in_n_sum)) / in_area
                    net_area = out_area if norm_ratio < 0.40 else (out_area + in_area)
                else:
                    net_area = out_area
            else:
                net_area = total_surface
        else:
            net_area = total_surface
    else:
        length_m = span_major
        thickness_m = span_minor
        height_m = dz
        net_area = total_surface

    return {
        "volume": round(net_volume, 5),
        "net_area": round(net_area, 5),
        "surface_area": round(total_surface, 5),
        "length": round(length_m, 4),
        "thickness": round(thickness_m, 4),
        "height": round(height_m, 4),
        "bbox": bbox,
        "footprint_pts": b_pts,
    }


def _resolve_model_unit_scales(model: Any) -> dict[str, float]:
    """Resolves exact SI conversion scales (length->m, area->m2, volume->m3, mass->kg) for an ifcopenshell model."""
    declared_types: set[str] = set()
    try:
        projects = model.by_type("IfcProject")
        if projects and getattr(projects[0], "UnitsInContext", None):
            for u in getattr(projects[0].UnitsInContext, "Units", ()) or ():
                ut = getattr(u, "UnitType", None)
                if ut:
                    declared_types.add(str(ut).upper())
    except Exception:
        pass

    def _safe_scale(utype: str, default: float) -> float:
        try:
            s = float(ifc_unit.calculate_unit_scale(model, utype))
            return s if (math.isfinite(s) and s > 0) else default
        except Exception:
            return default

    l_scale = _safe_scale("LENGTHUNIT", 1.0) if ("LENGTHUNIT" in declared_types or not declared_types) else 1.0
    a_scale = _safe_scale("AREAUNIT", l_scale**2) if "AREAUNIT" in declared_types else (l_scale**2)
    v_scale = _safe_scale("VOLUMEUNIT", l_scale**3) if "VOLUMEUNIT" in declared_types else (l_scale**3)
    m_scale_kg = (_safe_scale("MASSUNIT", 1000.0) / 1000.0) if "MASSUNIT" in declared_types else 1.0
    return {
        "length": l_scale,
        "area": a_scale,
        "volume": v_scale,
        "mass_kg": m_scale_kg,
    }


def _extract_qto_psets(
    element: Any,
    unit_scales: dict[str, float] | None = None,
) -> tuple[bool, dict[str, float]]:
    """Extracts and normalizes Qto_*BaseQuantities and dimensional Psets to SI (m, m2, m3, kg)."""
    scales = unit_scales or {"length": 1.0, "area": 1.0, "volume": 1.0, "mass_kg": 1.0}
    l_scale = scales.get("length", 1.0)
    a_scale = scales.get("area", 1.0)
    v_scale = scales.get("volume", 1.0)
    m_scale_kg = scales.get("mass_kg", 1.0)

    # Collect per-quantity explicit Unit overrides (type-level first, instance-level overrides)
    explicit_unit_scales: dict[str, float] = {}

    def _scan_pset_def_units(pdef: Any) -> None:
        if pdef is None:
            return
        if pdef.is_a("IfcElementQuantity"):
            for q in getattr(pdef, "Quantities", ()) or ():
                if q.is_a("IfcPhysicalComplexQuantity"):
                    for sub in getattr(q, "HasQuantities", ()) or ():
                        qu = getattr(sub, "Unit", None)
                        qname = getattr(sub, "Name", None)
                        if qu is not None and qname:
                            try:
                                us = float(ifc_unit.get_unit_scale(qu))
                                if sub.is_a("IfcQuantityWeight"):
                                    us /= 1000.0
                                if math.isfinite(us) and us > 0:
                                    explicit_unit_scales[str(qname)] = us
                            except Exception:
                                pass
                    continue
                qu = getattr(q, "Unit", None)
                qname = getattr(q, "Name", None)
                if qu is not None and qname:
                    try:
                        us = float(ifc_unit.get_unit_scale(qu))
                        if q.is_a("IfcQuantityWeight"):
                            us /= 1000.0
                        if math.isfinite(us) and us > 0:
                            explicit_unit_scales[str(qname)] = us
                    except Exception:
                        pass
        elif pdef.is_a("IfcPropertySet"):
            for prop in getattr(pdef, "HasProperties", ()) or ():
                if prop.is_a("IfcPropertySingleValue"):
                    pu = getattr(prop, "Unit", None)
                    pname = getattr(prop, "Name", None)
                    if pu is not None and pname:
                        try:
                            us = float(ifc_unit.get_unit_scale(pu))
                            if str(getattr(pu, "UnitType", "")).upper() == "MASSUNIT":
                                us /= 1000.0
                            if math.isfinite(us) and us > 0:
                                explicit_unit_scales[str(pname)] = us
                        except Exception:
                            pass

    try:
        el_type = ifc_elem.get_type(element)
        if el_type is not None:
            for pdef in getattr(el_type, "HasPropertySets", ()) or ():
                _scan_pset_def_units(pdef)
        for rel in getattr(element, "IsDefinedBy", ()) or ():
            if rel.is_a("IfcRelDefinesByProperties"):
                _scan_pset_def_units(getattr(rel, "RelatingPropertyDefinition", None))
    except Exception:
        pass

    psets = ifc_elem.get_psets(element, qtos_only=False) or {}
    qto_vals: dict[str, float] = {}
    has_qto = False

    for pset_name, props in psets.items():
        plow = pset_name.lower()
        if not ("qto_" in plow or "basequantities" in plow or "quantities" in plow or "dimensions" in plow):
            continue
        if "qto_" in plow or "basequantities" in plow:
            has_qto = True
        for k, val in props.items():
            if k == "id" or not isinstance(val, (int, float)) or isinstance(val, bool):
                continue
            fval = float(val)
            if fval <= 0 or not math.isfinite(fval):
                continue
            klow = k.lower()
            scale = explicit_unit_scales.get(k)
            if scale is None:
                if "volume" in klow:
                    scale = v_scale
                elif "area" in klow:
                    scale = a_scale
                elif "weight" in klow or "mass" in klow:
                    scale = m_scale_kg
                elif any(w in klow for w in ("length", "width", "height", "depth", "thickness", "perimeter")):
                    scale = l_scale
                else:
                    continue
            qto_vals[k] = round(fval * scale, 6)

    return has_qto, qto_vals


def _extract_parametric_linear_hints(element: Any, l_scale: float) -> dict[str, Any]:
    """Extracts exact world extrusion axis/depth or swept disk directrix length from IFC representation."""
    hints: dict[str, Any] = {}
    rep = getattr(element, "Representation", None)
    if rep is None:
        return hints

    world_rot = np.eye(3, dtype=np.float64)
    try:
        obj_place = getattr(element, "ObjectPlacement", None)
        if obj_place is not None:
            mat = ifc_placement.get_local_placement(obj_place)
            world_rot = np.asarray(mat[:3, :3], dtype=np.float64)
    except Exception:
        pass

    def _curve_len(curve: Any) -> float:
        if curve is None:
            return 0.0
        if curve.is_a("IfcPolyline"):
            pts = [np.asarray(p.Coordinates, dtype=np.float64) for p in (curve.Points or ())]
            return sum(float(np.linalg.norm(pts[i + 1] - pts[i])) for i in range(len(pts) - 1)) * l_scale
        if curve.is_a("IfcIndexedPolyCurve"):
            pl = getattr(curve, "Points", None)
            coords = list(getattr(pl, "CoordList", ()) or ()) if pl is not None else []
            if len(coords) >= 2:
                pts = [np.asarray(c, dtype=np.float64) for c in coords]
                return sum(float(np.linalg.norm(pts[i + 1] - pts[i])) for i in range(len(pts) - 1)) * l_scale
        if curve.is_a("IfcTrimmedCurve"):
            basis = getattr(curve, "BasisCurve", None)
            if basis is not None and basis.is_a("IfcCircle"):
                rad = float(getattr(basis, "Radius", 0.0) or 0.0) * l_scale
                if rad <= 0:
                    return 0.0
                t1 = getattr(curve, "Trim1", ()) or ()
                t2 = getattr(curve, "Trim2", ()) or ()
                sense = bool(getattr(curve, "SenseAgreement", True))
                p1 = next((x for x in t1 if hasattr(x, "is_a") and x.is_a("IfcCartesianPoint")), None)
                p2 = next((x for x in t2 if hasattr(x, "is_a") and x.is_a("IfcCartesianPoint")), None)
                if p1 is not None and p2 is not None:
                    pos = getattr(basis, "Position", None)
                    orig = np.asarray(pos.Location.Coordinates, dtype=np.float64) if (pos and pos.Location) else np.zeros(3)
                    c1 = np.asarray(p1.Coordinates, dtype=np.float64)
                    c2 = np.asarray(p2.Coordinates, dtype=np.float64)
                    n_dim = min(len(orig), len(c1), len(c2))
                    v1 = c1[:n_dim] - orig[:n_dim]
                    v2 = c2[:n_dim] - orig[:n_dim]
                    a1 = math.atan2(float(v1[1]), float(v1[0]))
                    a2 = math.atan2(float(v2[1]), float(v2[0]))
                    sweep = (a2 - a1) % (2.0 * math.pi) if sense else (a1 - a2) % (2.0 * math.pi)
                    if sweep < 1e-6:
                        sweep = 2.0 * math.pi
                    return rad * sweep
                v1_num = next((float(x.wrappedValue) for x in t1 if hasattr(x, "wrappedValue")), None)
                v2_num = next((float(x.wrappedValue) for x in t2 if hasattr(x, "wrappedValue")), None)
                if v1_num is not None and v2_num is not None:
                    diff = abs(v2_num - v1_num)
                    if max(abs(v1_num), abs(v2_num)) > 2.0 * math.pi + 0.1:
                        diff = math.radians(diff)
                    return rad * diff
            if basis is not None and basis.is_a("IfcLine"):
                t1 = getattr(curve, "Trim1", ()) or ()
                t2 = getattr(curve, "Trim2", ()) or ()
                p1 = next((x for x in t1 if hasattr(x, "is_a") and x.is_a("IfcCartesianPoint")), None)
                p2 = next((x for x in t2 if hasattr(x, "is_a") and x.is_a("IfcCartesianPoint")), None)
                if p1 is not None and p2 is not None:
                    return float(np.linalg.norm(np.asarray(p2.Coordinates) - np.asarray(p1.Coordinates))) * l_scale
        if curve.is_a("IfcCompositeCurve"):
            return sum(_curve_len(getattr(seg, "ParentCurve", None)) for seg in (curve.Segments or ()))
        return 0.0

    for sr in getattr(rep, "Representations", ()) or ():
        rep_id = str(getattr(sr, "RepresentationIdentifier", "") or "").lower()
        if rep_id not in ("body", "sweptsolid", ""):
            continue
        items = list(getattr(sr, "Items", ()) or ())
        if len(items) != 1:
            continue
        item = items[0]
        if item.is_a("IfcMappedItem"):
            ms = getattr(item, "MappingSource", None)
            mr = getattr(ms, "MappedRepresentation", None) if ms else None
            mitems = list(getattr(mr, "Items", ()) or ()) if mr else []
            if len(mitems) == 1:
                item = mitems[0]
        if item.is_a("IfcExtrudedAreaSolid"):
            depth = float(getattr(item, "Depth", 0.0) or 0.0) * l_scale
            ed = getattr(item, "ExtrudedDirection", None)
            if depth > 1e-6 and ed is not None:
                d_vec = np.asarray(ed.DirectionRatios, dtype=np.float64)
                if len(d_vec) == 3:
                    loc_rot = np.eye(3, dtype=np.float64)
                    pos = getattr(item, "Position", None)
                    if pos is not None:
                        try:
                            loc_rot = np.asarray(ifc_placement.get_axis2placement(pos)[:3, :3], dtype=np.float64)
                        except Exception:
                            pass
                    w_axis = world_rot @ (loc_rot @ d_vec)
                    wn = float(np.linalg.norm(w_axis))
                    if wn > 1e-9:
                        w_axis = w_axis / wn
                        hints["extrude_axis"] = (float(w_axis[0]), float(w_axis[1]), float(w_axis[2]))
                        hints["extrude_depth_m"] = depth
        elif item.is_a("IfcSweptDiskSolid"):
            dlen = _curve_len(getattr(item, "Directrix", None))
            r_out = float(getattr(item, "Radius", 0.0) or 0.0) * l_scale
            if dlen > 1e-6:
                hints["directrix_length_m"] = dlen
                if r_out > 1e-6:
                    hints["swept_outer_area_m2"] = 2.0 * math.pi * r_out * dlen

    return hints


def _resolve_storey_info(element: Any, length_scale: float) -> tuple[str, float | None]:
    try:
        container = ifc_elem.get_container(element)
        if container is not None:
            cname = str(getattr(container, "Name", "") or getattr(container, "LongName", "") or container.is_a())
            elev = getattr(container, "Elevation", None)
            elev_m = round(float(elev) * length_scale, 4) if isinstance(elev, (int, float)) else None
            return cname, elev_m
    except Exception:
        pass
    # Fallback via Decomposes (e.g., IfcSpace or aggregated element)
    try:
        cur = element
        visited: set[int] = set()
        while cur is not None and cur.id() not in visited:
            visited.add(cur.id())
            decomps = getattr(cur, "Decomposes", ()) or ()
            if not decomps:
                break
            parent = getattr(decomps[0], "RelatingObject", None)
            if parent is None:
                break
            if (parent.is_a("IfcSpatialStructureElement") or parent.is_a("IfcSpatialElement")) and not parent.is_a("IfcProject"):
                cname = str(getattr(parent, "Name", "") or getattr(parent, "LongName", "") or parent.is_a())
                elev = getattr(parent, "Elevation", None)
                elev_m = round(float(elev) * length_scale, 4) if isinstance(elev, (int, float)) else None
                return cname, elev_m
            cur = parent
    except Exception:
        pass
    return "Unassigned_Spatial_Container", None


def _element_richness_key(el: ExtractedIFCElement) -> tuple[int, int, int, float, float, float, int, str]:
    """Deterministic richness comparator so federated duplicate GlobalIds pick the richest model regardless of order."""
    return (
        1 if el.has_geometry else 0,
        1 if (el.net_volume_m3 > 1e-6 or el.net_area_m2 > 1e-6 or el.length_m > 1e-5) else 0,
        1 if el.has_qto_pset else 0,
        round(el.net_volume_m3, 6),
        round(el.net_area_m2, 6),
        round(el.length_m, 6),
        len(el.qto_pset_values),
        el.source_file,
    )


def _merge_duplicate_global_ids(
    raw_elements: list[ExtractedIFCElement],
) -> tuple[list[ExtractedIFCElement], dict[str, list[str]]]:
    """Deduplicates federated GlobalIds deterministically by selecting the richest representation."""
    by_gid: dict[str, list[ExtractedIFCElement]] = defaultdict(list)
    gid_order: list[str] = []
    for el in raw_elements:
        if el.global_id not in by_gid:
            gid_order.append(el.global_id)
        by_gid[el.global_id].append(el)

    deduped: list[ExtractedIFCElement] = []
    dup_gids: dict[str, list[str]] = {}

    for gid in gid_order:
        grp = by_gid[gid]
        if len(grp) == 1:
            deduped.append(grp[0])
            continue
        dup_gids[gid] = sorted(e.source_file for e in grp)
        ranked = sorted(grp, key=_element_richness_key, reverse=True)
        best = ranked[0]
        merged_qto = dict(best.qto_pset_values)
        merged_has_qto = best.has_qto_pset
        merged_storey = best.storey
        merged_elev = best.storey_elevation_m
        merged_weight = best.gross_weight_kg
        merged_openings = list(best.openings)

        for sib in ranked[1:]:
            for qk, qv in sib.qto_pset_values.items():
                if qk not in merged_qto:
                    merged_qto[qk] = qv
            if sib.has_qto_pset:
                merged_has_qto = True
            if merged_storey == "Unassigned_Spatial_Container" and sib.storey != "Unassigned_Spatial_Container":
                merged_storey = sib.storey
                merged_elev = sib.storey_elevation_m
            if merged_weight <= 0 and sib.gross_weight_kg > 0:
                merged_weight = sib.gross_weight_kg
            if not merged_openings and sib.openings:
                merged_openings = list(sib.openings)

        deduped.append(
            ExtractedIFCElement(
                global_id=best.global_id,
                ifc_class=best.ifc_class,
                type_name=best.type_name,
                class_type_key=best.class_type_key,
                name=best.name,
                storey=merged_storey,
                storey_elevation_m=merged_elev,
                source_file=best.source_file,
                net_volume_m3=best.net_volume_m3,
                net_area_m2=best.net_area_m2,
                total_surface_area_m2=best.total_surface_area_m2,
                length_m=best.length_m,
                width_or_thk_m=best.width_or_thk_m,
                height_m=best.height_m,
                bbox_3d_m=list(best.bbox_3d_m),
                verts_2d=list(best.verts_2d),
                qto_pset_values=merged_qto,
                has_qto_pset=merged_has_qto,
                has_geometry=best.has_geometry,
                gross_weight_kg=merged_weight,
                extraction_backend=best.extraction_backend,
                is_aggregate_parent=best.is_aggregate_parent,
                openings=merged_openings,
            )
        )

    return deduped, dup_gids


def _serialize_ifc_cache_payload(
    elements: list[ExtractedIFCElement],
    schemas: list[str],
    storeys: dict[str, float | None],
    rooms: list[dict[str, Any]],
    duplicate_gids: dict[str, list[str]],
    aggregate_parents: list[dict[str, Any]],
) -> str:
    payload = {
        "cache_version": _CACHE_SCHEMA_VERSION,
        "schemas": schemas,
        "storeys": storeys,
        "rooms": rooms,
        "duplicate_gids": duplicate_gids,
        "aggregate_parents": aggregate_parents,
        "elements": [asdict(el) for el in elements],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _deserialize_ifc_cache_payload(raw_json: str) -> dict[str, Any] | None:
    data = json.loads(raw_json)
    if not isinstance(data, dict) or data.get("cache_version") != _CACHE_SCHEMA_VERSION:
        return None
    raw_els = data.get("elements")
    if not isinstance(raw_els, list):
        return None
    elements: list[ExtractedIFCElement] = []
    for item in raw_els:
        if not isinstance(item, dict):
            return None
        v2d_raw = item.get("verts_2d") or []
        v2d = [(float(pt[0]), float(pt[1])) for pt in v2d_raw if isinstance(pt, (list, tuple)) and len(pt) >= 2]
        elements.append(
            ExtractedIFCElement(
                global_id=str(item["global_id"]),
                ifc_class=str(item["ifc_class"]),
                type_name=str(item["type_name"]),
                class_type_key=str(item["class_type_key"]),
                name=str(item["name"]),
                storey=str(item["storey"]),
                storey_elevation_m=(
                    float(item["storey_elevation_m"]) if item.get("storey_elevation_m") is not None else None
                ),
                source_file=str(item["source_file"]),
                net_volume_m3=float(item["net_volume_m3"]),
                net_area_m2=float(item["net_area_m2"]),
                total_surface_area_m2=float(item["total_surface_area_m2"]),
                length_m=float(item["length_m"]),
                width_or_thk_m=float(item["width_or_thk_m"]),
                height_m=float(item["height_m"]),
                bbox_3d_m=[float(x) for x in (item.get("bbox_3d_m") or [0.0] * 6)],
                verts_2d=v2d,
                qto_pset_values={str(k): float(v) for k, v in (item.get("qto_pset_values") or {}).items()},
                has_qto_pset=bool(item.get("has_qto_pset", False)),
                has_geometry=bool(item.get("has_geometry", False)),
                gross_weight_kg=float(item.get("gross_weight_kg", 0.0)),
                extraction_backend=str(item.get("extraction_backend", "ifcopenshell")),
                is_aggregate_parent=bool(item.get("is_aggregate_parent", False)),
                openings=list(item.get("openings") or []),
            )
        )
    return {
        "elements": elements,
        "schemas": [str(s) for s in (data.get("schemas") or [])],
        "storeys": {str(k): (float(v) if v is not None else None) for k, v in (data.get("storeys") or {}).items()},
        "rooms": list(data.get("rooms") or []),
        "duplicate_gids": {str(k): [str(f) for f in v] for k, v in (data.get("duplicate_gids") or {}).items()},
        "aggregate_parents": list(data.get("aggregate_parents") or []),
    }


def _safe_read_private_json(cache_path: Path) -> dict[str, Any] | None:
    uid = os.getuid() if hasattr(os, "getuid") else None
    try:
        if not cache_path.exists() or cache_path.is_symlink() or not cache_path.is_file():
            return None
        if uid is not None and cache_path.stat().st_uid != uid:
            return None
        return _deserialize_ifc_cache_payload(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _safe_write_private_json(cache_path: Path, payload_str: str) -> None:
    uid = os.getuid() if hasattr(os, "getuid") else None
    tmp_path: Path | None = None
    try:
        if cache_path.is_symlink():
            return
        if uid is not None and cache_path.parent.stat().st_uid != uid:
            return
        fd, tmp_name = tempfile.mkstemp(prefix=".ifc_cache_", suffix=".tmp", dir=str(cache_path.parent))
        tmp_path = Path(tmp_name)
        try:
            if uid is not None:
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload_str)
            os.replace(str(tmp_path), str(cache_path))
            tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


class IFCAdapter(BaseQTOAdapter):
    """Deterministic IFC2x3 / IFC4 / IFC4.3 & Federated BIM Adapter."""

    def __init__(self, source_paths: Sequence[Path], cache_dir: Path | None = None) -> None:
        self.source_paths = [Path(p).resolve() for p in source_paths]
        self.cache_dir = Path(cache_dir).resolve() if cache_dir is not None else None
        self._sha256: str | None = None
        self._elements: list[ExtractedIFCElement] = []
        self._schemas: list[str] = []
        self._storeys: dict[str, float | None] = {}
        self._rooms: list[dict[str, Any]] = []
        self._duplicate_gids: dict[str, list[str]] = {}
        self._aggregate_parents: list[dict[str, Any]] = []

    @property
    def sha256(self) -> str:
        if self._sha256 is None:
            self._sha256 = compute_sha256(self.source_paths)
        return self._sha256

    @property
    def duplicate_global_ids(self) -> dict[str, list[str]]:
        """Mapping of duplicate federated IFC GlobalIds to sorted source filenames."""
        return dict(self._duplicate_gids)

    @property
    def extraction_backend(self) -> str:
        return "ifcopenshell" if HAS_IFCOPENSHELL else "pure_step_fallback"

    def _apply_cached_state(self, state: dict[str, Any]) -> list[ExtractedIFCElement]:
        self._elements = list(state["elements"])
        self._schemas = list(state["schemas"])
        self._storeys = dict(state["storeys"])
        self._rooms = list(state.get("rooms") or [])
        self._duplicate_gids = dict(state.get("duplicate_gids") or {})
        self._aggregate_parents = list(state.get("aggregate_parents") or [])
        return self._elements

    def extract_elements(self) -> list[ExtractedIFCElement]:
        if self._elements:
            return self._elements

        mode_tag = "full" if HAS_IFCOPENSHELL else "step"
        key = f"v{_CACHE_SCHEMA_VERSION}:{mode_tag}:{self.sha256}"
        if key in _MEM_IFC_CACHE:
            return self._apply_cached_state(_MEM_IFC_CACHE[key])

        priv_dir = resolve_private_cache_dir(self.cache_dir, subdir="geom")
        json_cache_path = (priv_dir / f"ifc_v{_CACHE_SCHEMA_VERSION}_{mode_tag}_{self.sha256[:24]}.json") if priv_dir else None
        if json_cache_path is not None:
            loaded = _safe_read_private_json(json_cache_path)
            if loaded is not None:
                _MEM_IFC_CACHE[key] = loaded
                return self._apply_cached_state(loaded)

        # Always iterate source paths in canonical sorted order so federated extraction is order-independent
        canonical_paths = sorted(self.source_paths)
        raw_elements_out: list[ExtractedIFCElement] = []
        rooms_out: list[dict[str, Any]] = []
        agg_parents_out: list[dict[str, Any]] = []
        schemas_out: list[str] = []
        storeys_out: dict[str, float | None] = {}

        if not HAS_IFCOPENSHELL:
            for spath in canonical_paths:
                schema, storeys_map, raw_els, step_meta = parse_ifc_step_file_full(spath)
                schemas_out.append(schema)
                storeys_out.update(storeys_map)
                rooms_out.extend(step_meta.get("rooms") or [])
                agg_parents_out.extend(step_meta.get("aggregate_parents") or [])
                for rd in raw_els:
                    raw_elements_out.append(ExtractedIFCElement(**rd))
        else:
            num_threads = max(1, min(8, os.cpu_count() or 2))

            for spath in canonical_paths:
                model = ifcopenshell.open(str(spath))
                schemas_out.append(str(model.schema))
                unit_scales = _resolve_model_unit_scales(model)
                l_scale = unit_scales["length"]

                for st_cls in ("IfcBuildingStorey", "IfcSpatialStructureElement"):
                    try:
                        for st in model.by_type(st_cls):
                            if st.is_a() in ("IfcProject", "IfcSite", "IfcBuilding", "IfcSpace"):
                                continue
                            sname = str(getattr(st, "Name", "") or getattr(st, "LongName", "") or st.is_a())
                            elev = getattr(st, "Elevation", None)
                            elev_m = round(float(elev) * l_scale, 4) if isinstance(elev, (int, float)) else None
                            storeys_out[sname] = elev_m
                    except Exception:
                        continue

                geom_map: dict[int, dict[str, Any]] = {}
                space_geom_map: dict[int, dict[str, Any]] = {}
                opening_geom_map: dict[int, dict[str, Any]] = {}
                linear_hints_by_id: dict[int, dict[str, Any]] = {}

                products = model.by_type("IfcElement")
                if not products:
                    products = [
                        p for p in model.by_type("IfcProduct") if not any(p.is_a(sc) for sc in SKIP_IFC_CLASSES)
                    ]

                # Pre-extract extrusion axes for linear MEP/structural elements so _compute_mesh_quantities
                # uses the true flow axis even on short wide duct spools
                for prod in products:
                    cls_l = prod.is_a().lower()
                    if any(k in cls_l for k in ("pipe", "duct", "flowsegment", "conduit", "beam", "member")):
                        hints = _extract_parametric_linear_hints(prod, l_scale)
                        if hints:
                            linear_hints_by_id[prod.id()] = hints

                settings = ifcopenshell.geom.settings()
                settings.set(settings.USE_WORLD_COORDS, True)
                try:
                    iterator = ifcopenshell.geom.iterator(settings, model, num_threads)
                    if iterator.initialize():
                        while True:
                            shape = iterator.get()
                            ent = model.by_id(shape.id)
                            if ent.is_a("IfcSpace"):
                                space_geom_map[shape.id] = _compute_mesh_quantities(
                                    shape.geometry.verts, shape.geometry.faces, "IfcSlab"
                                )
                            elif ent.is_a("IfcOpeningElement"):
                                opening_geom_map[shape.id] = _compute_mesh_quantities(
                                    shape.geometry.verts, shape.geometry.faces, "IfcSlab"
                                )
                            elif ent.is_a() not in SKIP_IFC_CLASSES and not any(ent.is_a(sc) for sc in SKIP_IFC_CLASSES):
                                p_axis = linear_hints_by_id.get(shape.id, {}).get("extrude_axis")
                                geom_map[shape.id] = _compute_mesh_quantities(
                                    shape.geometry.verts,
                                    shape.geometry.faces,
                                    ent.is_a(),
                                    preferred_axis=p_axis,
                                )
                            if not iterator.next():
                                break
                except Exception:
                    pass

                # Extract IfcSpace rooms into intelligence.rooms (never added to takeoff elements)
                try:
                    for sp in model.by_type("IfcSpace"):
                        sp_gid = str(getattr(sp, "GlobalId", "") or f"SPACE_{sp.id()}")
                        sp_name = str(getattr(sp, "Name", "") or "").strip()
                        sp_long = str(getattr(sp, "LongName", "") or "").strip()
                        rname = sp_long or sp_name or f"Space_{sp.id()}"
                        sp_storey, _ = _resolve_storey_info(sp, l_scale)
                        _, sp_qto = _extract_qto_psets(sp, unit_scales)
                        sp_qlow = {k.lower(): v for k, v in sp_qto.items()}
                        area_m2 = float(
                            sp_qlow.get("netfloorarea")
                            or sp_qlow.get("grossfloorarea")
                            or sp_qlow.get("netarea")
                            or sp_qlow.get("grossarea")
                            or 0.0
                        )
                        perim_m = float(
                            sp_qlow.get("netperimeter")
                            or sp_qlow.get("grossperimeter")
                            or sp_qlow.get("perimeter")
                            or 0.0
                        )
                        sg = space_geom_map.get(sp.id())
                        if sg is None:
                            try:
                                sh = ifcopenshell.geom.create_shape(settings, sp)
                                sg = _compute_mesh_quantities(sh.geometry.verts, sh.geometry.faces, "IfcSlab")
                            except Exception:
                                sg = None
                        bbox2 = [0.0, 0.0, 0.0, 0.0]
                        centroid = [0.0, 0.0]
                        if sg is not None:
                            if area_m2 <= 0:
                                area_m2 = float(sg["net_area"])
                            b3 = sg["bbox"]
                            bbox2 = [b3[0], b3[1], b3[3], b3[4]]
                            centroid = [round(0.5 * (b3[0] + b3[3]), 4), round(0.5 * (b3[1] + b3[4]), 4)]
                        rooms_out.append(
                            {
                                "room_id": sp_gid,
                                "name": rname,
                                "bbox": bbox2,
                                "area_raw": round(area_m2, 4),
                                "perimeter_raw": round(perim_m, 4),
                                "centroid": centroid,
                                "layer": sp_storey,
                            }
                        )
                except Exception:
                    pass

                # Build elements for this model indexed by step id for aggregate resolution
                model_els_by_id: dict[int, ExtractedIFCElement] = {}
                for prod in products:
                    if any(prod.is_a(sc) for sc in SKIP_IFC_CLASSES):
                        continue
                    gid = str(getattr(prod, "GlobalId", "") or f"ID_{prod.id()}")
                    ifc_cls = prod.is_a()
                    cls_low = ifc_cls.lower()
                    el_type = ifc_elem.get_type(prod)
                    tname = str(
                        (getattr(el_type, "Name", None) if el_type else None)
                        or getattr(prod, "ObjectType", None)
                        or getattr(prod, "Name", None)
                        or "Default"
                    ).strip()
                    if ":" in tname and tname.rsplit(":", 1)[-1].isdigit():
                        tname = tname.rsplit(":", 1)[0].strip()

                    class_key = f"{ifc_cls}::{tname}"
                    storey_name, storey_elev = _resolve_storey_info(prod, l_scale)
                    has_qto, qto_vals = _extract_qto_psets(prod, unit_scales)
                    qlow = {k.lower(): v for k, v in qto_vals.items()}
                    gdata = geom_map.get(prod.id())
                    hints = linear_hints_by_id.get(prod.id(), {})

                    vol_m3 = float(gdata["volume"]) if gdata else 0.0
                    area_m2 = float(gdata["net_area"]) if gdata else 0.0
                    surf_m2 = float(gdata["surface_area"]) if gdata else 0.0
                    len_m = float(gdata["length"]) if gdata else 0.0
                    thk_m = float(gdata["thickness"]) if gdata else 0.0
                    h_m = float(gdata["height"]) if gdata else 0.0
                    bbox_3d = list(gdata["bbox"]) if gdata else [0.0] * 6
                    verts_2d = list(gdata["footprint_pts"]) if gdata else []
                    has_geom = gdata is not None and (vol_m3 > 0 or surf_m2 > 0)

                    # Linear MEP/structural parametric & normalized Qto length/area refinements
                    is_mep_linear = any(k in cls_low for k in ("pipe", "duct", "flowsegment", "conduit"))
                    is_struct_linear = any(k in cls_low for k in ("beam", "member", "railing", "cable"))
                    if is_mep_linear or is_struct_linear:
                        if hints.get("directrix_length_m", 0.0) > 1e-5:
                            len_m = round(float(hints["directrix_length_m"]), 4)
                        elif hints.get("extrude_depth_m", 0.0) > 1e-5:
                            ex_depth = float(hints["extrude_depth_m"])
                            ex_axis = hints.get("extrude_axis") or (0.0, 0.0, 1.0)
                            # For vertically-extruded horizontal beams (plan rectangle extruded by beam depth),
                            # extrude_depth_m is the beam depth, NOT the span length!
                            if is_mep_linear or abs(float(ex_axis[2])) < 0.7 or ex_depth >= len_m * 0.9:
                                len_m = round(ex_depth, 4)
                        q_len = float(qlow.get("length") or 0.0)
                        if q_len > 1e-5 and (is_mep_linear or len_m <= 1e-5):
                            len_m = round(q_len, 4)

                    if is_mep_linear:
                        q_outer = float(qlow.get("outersurfacearea") or 0.0)
                        if q_outer > 1e-5:
                            area_m2 = round(q_outer, 5)
                            if surf_m2 <= 0:
                                surf_m2 = area_m2
                        elif hints.get("swept_outer_area_m2", 0.0) > 1e-5:
                            area_m2 = round(float(hints["swept_outer_area_m2"]), 5)

                    if any(k in cls_low for k in ("column", "pile")) and len_m <= 1e-5:
                        q_col_len = float(qlow.get("length") or qlow.get("height") or 0.0)
                        if q_col_len > 1e-5:
                            len_m = round(q_col_len, 4)

                    # Parametric OverallWidth * OverallHeight fallback for IfcDoor/IfcWindow lacking 3D Body rep
                    if not has_geom and any(k in cls_low for k in ("door", "window")):
                        oh_raw = getattr(prod, "OverallHeight", None)
                        ow_raw = getattr(prod, "OverallWidth", None)
                        if isinstance(oh_raw, (int, float)) and not isinstance(oh_raw, bool) and float(oh_raw) > 0:
                            h_m = round(float(oh_raw) * l_scale, 4)
                        elif qlow.get("overallheight") or qlow.get("height"):
                            h_m = round(float(qlow.get("overallheight") or qlow.get("height") or 0.0), 4)
                        if isinstance(ow_raw, (int, float)) and not isinstance(ow_raw, bool) and float(ow_raw) > 0:
                            thk_m = round(float(ow_raw) * l_scale, 4)
                        elif qlow.get("overallwidth") or qlow.get("width"):
                            thk_m = round(float(qlow.get("overallwidth") or qlow.get("width") or 0.0), 4)
                        q_dw_area = float(qlow.get("area") or qlow.get("netarea") or 0.0)
                        if q_dw_area > 1e-5:
                            area_m2 = round(q_dw_area, 5)
                        elif thk_m > 0 and h_m > 0:
                            area_m2 = round(thk_m * h_m, 4)
                        if area_m2 > 0:
                            surf_m2 = max(surf_m2, area_m2)
                            has_geom = True

                    gross_weight_kg = round(
                        float(qlow.get("grossweight") or qlow.get("netweight") or qlow.get("weight") or qlow.get("mass") or 0.0),
                        4,
                    )

                    # Extract voiding IfcOpeningElement metadata for downstream MOM threshold rules
                    openings_meta: list[dict[str, Any]] = []
                    for vrel in getattr(prod, "HasOpenings", ()) or ():
                        op_el = getattr(vrel, "RelatedOpeningElement", None)
                        if op_el is None:
                            continue
                        og = opening_geom_map.get(op_el.id())
                        if og is None:
                            try:
                                osh = ifcopenshell.geom.create_shape(settings, op_el)
                                og = _compute_mesh_quantities(osh.geometry.verts, osh.geometry.faces, "IfcSlab")
                                opening_geom_map[op_el.id()] = og
                            except Exception:
                                og = None
                        if og is not None:
                            if any(k in cls_low for k in ("wall", "curtainwall")):
                                ob = og["bbox"]
                                op_w = max(ob[3] - ob[0], ob[4] - ob[1])
                                op_h = max(0.0, ob[5] - ob[2])
                                op_area = op_w * op_h
                                op_vol = op_area * thk_m if thk_m > 0 else og["volume"]
                            else:
                                op_area = og["net_area"]
                                op_vol = op_area * thk_m if thk_m > 0 else og["volume"]
                            openings_meta.append(
                                {
                                    "global_id": str(getattr(op_el, "GlobalId", "") or f"OP_{op_el.id()}"),
                                    "area_m2": round(float(op_area), 5),
                                    "volume_m3": round(float(min(op_vol, og["volume"]) if og["volume"] > 0 else op_vol), 5),
                                }
                            )

                    el_obj = ExtractedIFCElement(
                        global_id=gid,
                        ifc_class=ifc_cls,
                        type_name=tname,
                        class_type_key=class_key,
                        name=str(getattr(prod, "Name", "") or tname),
                        storey=storey_name,
                        storey_elevation_m=storey_elev,
                        source_file=spath.name,
                        net_volume_m3=vol_m3,
                        net_area_m2=area_m2,
                        total_surface_area_m2=surf_m2,
                        length_m=len_m,
                        width_or_thk_m=thk_m,
                        height_m=h_m,
                        bbox_3d_m=bbox_3d,
                        verts_2d=verts_2d,
                        qto_pset_values=qto_vals,
                        has_qto_pset=has_qto,
                        has_geometry=has_geom,
                        gross_weight_kg=gross_weight_kg,
                        extraction_backend="ifcopenshell",
                        is_aggregate_parent=False,
                        openings=openings_meta,
                    )
                    model_els_by_id[prod.id()] = el_obj
                    raw_elements_out.append(el_obj)

                # Detect IsDecomposedBy parent-child aggregates and strip redundant container mesh
                for prod in products:
                    prec = model_els_by_id.get(prod.id())
                    if prec is None:
                        continue
                    decomps = getattr(prod, "IsDecomposedBy", ()) or ()
                    child_recs: list[ExtractedIFCElement] = []
                    for rel in decomps:
                        for child in getattr(rel, "RelatedObjects", ()) or ():
                            crec = model_els_by_id.get(child.id())
                            if crec is not None:
                                child_recs.append(crec)
                    if not child_recs:
                        continue
                    child_geom_count = sum(1 for c in child_recs if c.has_geometry)
                    parent_had_geom = bool(prec.has_geometry)
                    stripped = False
                    prec.is_aggregate_parent = True
                    if parent_had_geom and child_geom_count > 0:
                        prec.net_volume_m3 = 0.0
                        prec.net_area_m2 = 0.0
                        prec.total_surface_area_m2 = 0.0
                        prec.length_m = 0.0
                        prec.has_geometry = False
                        stripped = True
                    agg_parents_out.append(
                        {
                            "parent_global_id": prec.global_id,
                            "parent_class": prec.ifc_class,
                            "parent_name": prec.name,
                            "child_count": len(child_recs),
                            "child_with_geometry_count": child_geom_count,
                            "parent_had_geometry": parent_had_geom,
                            "stripped_parent_geometry": stripped,
                        }
                    )

        # Deduplicate federated duplicate GlobalIds deterministically by richest representation
        deduped_elements, dup_gids = _merge_duplicate_global_ids(raw_elements_out)

        # Deduplicate rooms by room_id deterministically across federated models
        seen_rooms: set[str] = set()
        deduped_rooms: list[dict[str, Any]] = []
        for rm in rooms_out:
            rid = str(rm.get("room_id") or "")
            if rid and rid in seen_rooms:
                continue
            if rid:
                seen_rooms.add(rid)
            deduped_rooms.append(rm)

        state = {
            "elements": deduped_elements,
            "schemas": schemas_out,
            "storeys": storeys_out,
            "rooms": deduped_rooms,
            "duplicate_gids": dup_gids,
            "aggregate_parents": agg_parents_out,
        }
        _MEM_IFC_CACHE[key] = state
        if json_cache_path is not None:
            payload_str = _serialize_ifc_cache_payload(
                deduped_elements,
                schemas_out,
                storeys_out,
                deduped_rooms,
                dup_gids,
                agg_parents_out,
            )
            _safe_write_private_json(json_cache_path, payload_str)
        return self._apply_cached_state(state)

    def _detect_3d_element_clashes(self, elements: list[ExtractedIFCElement]) -> list[tuple[str, str, float]]:
        candidates = [
            el
            for el in elements
            if el.has_geometry
            and el.net_volume_m3 > 0.02
            and any(k in el.ifc_class.lower() for k in ("wall", "column", "slab", "beam"))
        ]
        if len(candidates) < 2 or len(candidates) > 6000:
            return []

        boxes_2d = [box(el.bbox_3d_m[0], el.bbox_3d_m[1], el.bbox_3d_m[3], el.bbox_3d_m[4]) for el in candidates]
        tree = STRtree(boxes_2d)
        clashes: list[tuple[str, str, float]] = []

        for i, el_a in enumerate(candidates):
            ax0, ay0, az0, ax1, ay1, az1 = el_a.bbox_3d_m
            hits = tree.query(boxes_2d[i])
            for j_raw in hits:
                j = int(j_raw)
                if j <= i:
                    continue
                el_b = candidates[j]
                bx0, by0, bz0, bx1, by1, bz1 = el_b.bbox_3d_m
                ox = min(ax1, bx1) - max(ax0, bx0)
                oy = min(ay1, by1) - max(ay0, by0)
                oz = min(az1, bz1) - max(az0, bz0)
                if ox > 0.05 and oy > 0.05 and oz > 0.05:
                    ov_vol = ox * oy * oz
                    min_el_vol = min(el_a.net_volume_m3, el_b.net_volume_m3)
                    aabb_a = max(1e-6, (ax1 - ax0) * (ay1 - ay0) * (az1 - az0))
                    aabb_b = max(1e-6, (bx1 - bx0) * (by1 - by0) * (bz1 - bz0))
                    fill_a = el_a.net_volume_m3 / aabb_a
                    fill_b = el_b.net_volume_m3 / aabb_b
                    if fill_a > 0.45 and fill_b > 0.45 and ov_vol >= 0.05 and ov_vol >= 0.10 * min_el_vol:
                        clashes.append((el_a.global_id, el_b.global_id, round(ov_vol, 4)))
                        if len(clashes) >= 50:
                            return clashes
        return clashes

    def inspect(self) -> CanonicalInspection:
        elements = self.extract_elements()
        sha = self.sha256
        defects: list[DefectItem] = []

        valid_geoms = [e for e in elements if e.has_geometry and any(v != 0.0 for v in e.bbox_3d_m)]
        if valid_geoms:
            extents = [
                round(min(e.bbox_3d_m[0] for e in valid_geoms), 4),
                round(min(e.bbox_3d_m[1] for e in valid_geoms), 4),
                round(max(e.bbox_3d_m[3] for e in valid_geoms), 4),
                round(max(e.bbox_3d_m[4] for e in valid_geoms), 4),
            ]
        else:
            extents = [0.0, 0.0, 0.0, 0.0]

        if self._duplicate_gids:
            defects.append(
                DefectItem(
                    code="DUPLICATE_IFC_GLOBAL_ID",
                    severity="HIGH",
                    category="FEDERATION_DUPLICATE",
                    message=(
                        f"Detected {len(self._duplicate_gids)} duplicate IFC GlobalIds across federated files "
                        "(deduplicated deterministically by richest geometry/Qto representation)."
                    ),
                    entity_ids=list(self._duplicate_gids.keys())[:30],
                    metrics={"duplicate_count": len(self._duplicate_gids)},
                )
            )

        if self._aggregate_parents:
            stripped_parents = [a for a in self._aggregate_parents if a.get("stripped_parent_geometry")]
            agg_sev = "HIGH" if stripped_parents else "INFO"
            agg_msg = (
                f"Detected {len(self._aggregate_parents)} decomposed IFC aggregate parent(s) "
                f"({len(stripped_parents)} carried redundant parent mesh stripped to prevent child double-counting)."
            )
            defects.append(
                DefectItem(
                    code="IFC_AGGREGATE_DECOMPOSITION",
                    severity=agg_sev,
                    category="IFC_AGGREGATE",
                    message=agg_msg,
                    entity_ids=[str(a["parent_global_id"]) for a in self._aggregate_parents[:30]],
                    metrics={
                        "aggregate_parent_count": len(self._aggregate_parents),
                        "stripped_parent_geometry_count": len(stripped_parents),
                        "samples": self._aggregate_parents[:10],
                    },
                )
            )

        no_geom = [el.global_id for el in elements if not el.has_geometry]
        if no_geom:
            defects.append(
                DefectItem(
                    code="IFC_ELEMENT_WITHOUT_GEOMETRY",
                    severity="MEDIUM",
                    category="GEOMETRY",
                    message=f"{len(no_geom)} IFC elements lack 3D geometric representation (counted by occurrence only).",
                    entity_ids=no_geom[:30],
                )
            )

        missing_qto_ids: list[str] = []
        mismatch_ids: list[str] = []
        mismatch_samples: list[dict[str, Any]] = []

        for el in elements:
            if not el.has_qto_pset:
                missing_qto_ids.append(el.global_id)
                continue
            q_vol = el.qto_pset_values.get("NetVolume")
            flagged_el = False
            if q_vol and el.net_volume_m3 > 1e-4:
                rel_diff = abs(el.net_volume_m3 - q_vol) / el.net_volume_m3
                if rel_diff > 0.01:
                    mismatch_ids.append(el.global_id)
                    flagged_el = True
                    if len(mismatch_samples) < 10:
                        mismatch_samples.append(
                            {
                                "global_id": el.global_id,
                                "class": el.ifc_class,
                                "metric": "NetVolume",
                                "geom_net_volume_m3": round(el.net_volume_m3, 4),
                                "qto_net_volume": round(q_vol, 4),
                                "delta_pct": round(rel_diff * 100.0, 2),
                            }
                        )
            if not flagged_el and el.net_area_m2 > 1e-4:
                cls_low = el.ifc_class.lower()
                q_area: float | None = None
                area_tol = 0.01
                if any(k in cls_low for k in ("pipe", "duct", "flowsegment", "conduit")):
                    q_area = el.qto_pset_values.get("OuterSurfaceArea")
                elif any(k in cls_low for k in ("plate", "slab", "covering", "pavement", "course", "footing", "roof")):
                    q_area = el.qto_pset_values.get("NetArea") or el.qto_pset_values.get("NetFootprintArea")
                elif any(k in cls_low for k in ("wall", "curtainwall")):
                    q_area = el.qto_pset_values.get("NetSideArea") or el.qto_pset_values.get("NetArea")
                    area_tol = 0.05
                if q_area and q_area > 1e-4:
                    rel_a = abs(el.net_area_m2 - q_area) / el.net_area_m2
                    if rel_a > area_tol:
                        mismatch_ids.append(el.global_id)
                        if len(mismatch_samples) < 10:
                            mismatch_samples.append(
                                {
                                    "global_id": el.global_id,
                                    "class": el.ifc_class,
                                    "metric": "NetArea",
                                    "geom_net_area_m2": round(el.net_area_m2, 4),
                                    "qto_net_area_m2": round(q_area, 4),
                                    "delta_pct": round(rel_a * 100.0, 2),
                                }
                            )

        if missing_qto_ids:
            if HAS_IFCOPENSHELL:
                qto_msg = (
                    f"{len(missing_qto_ids)}/{len(elements)} IFC elements lack Qto_*BaseQuantities. "
                    "Engine computes authoritative quantities directly from 3D BRep geometry."
                )
                qto_sev = "INFO"
            else:
                qto_msg = (
                    f"{len(missing_qto_ids)}/{len(elements)} IFC elements lack exported Qto_*BaseQuantities "
                    "and were evaluated via the pure-Python STEP geometry/fallback parser. "
                    "To verify complex BRep/NURBS solids offline, export base quantities or install openqto[bim]."
                )
                qto_sev = "MEDIUM"
            defects.append(
                DefectItem(
                    code="MISSING_QTO_PSET",
                    severity=qto_sev,
                    category="IFC_QUANTITIES",
                    message=qto_msg,
                    entity_ids=missing_qto_ids[:30],
                    metrics={"missing_count": len(missing_qto_ids), "total_elements": len(elements)},
                )
            )

        if mismatch_ids:
            defects.append(
                DefectItem(
                    code="QTO_GEOMETRY_MISMATCH",
                    severity="HIGH",
                    category="IFC_QUANTITIES",
                    message=(
                        f"Detected {len(mismatch_ids)} IFC elements where SI-normalized Qto_* quantities deviate "
                        "from true 3D BRep geometry (likely unsubtracted openings or stale exporter psets)."
                    ),
                    entity_ids=mismatch_ids[:30],
                    metrics={"samples": mismatch_samples},
                )
            )

        clashes = self._detect_3d_element_clashes(elements)
        if clashes:
            defects.append(
                DefectItem(
                    code="UNJOINED_3D_ELEMENT_OVERLAP",
                    severity="MEDIUM",
                    category="WALL_SLAB_JUNCTIONS",
                    message=f"Detected {len(clashes)} overlapping 3D element pairs (unjoined Wall/Column/Slab intersections).",
                    entity_ids=[c[0] for c in clashes[:15]] + [c[1] for c in clashes[:15]],
                    metrics={"sample_overlaps_m3": [{"a": c[0], "b": c[1], "est_overlap_m3": c[2]} for c in clashes[:10]]},
                )
            )

        grouped: dict[str, list[ExtractedIFCElement]] = defaultdict(list)
        for el in elements:
            grouped[el.class_type_key].append(el)

        profiles: list[LayerOrClassProfile] = []
        for ckey in sorted(grouped.keys()):
            grp = grouped[ckey]
            ifc_cls = grp[0].ifc_class
            vols = [e.net_volume_m3 for e in grp if e.net_volume_m3 > 0]
            areas = [e.net_area_m2 for e in grp if e.net_area_m2 > 0]
            lens = [e.length_m for e in grp if e.length_m > 0]
            storeys = sorted({e.storey for e in grp})
            profiles.append(
                LayerOrClassProfile(
                    name=ckey,
                    source_kind="IFC_CLASS_TYPE",
                    entity_count=len(grp),
                    entity_types={ifc_cls: len(grp)},
                    suggested_role="CANDIDATE_TAKEOFF",
                    length_stats_raw={
                        "count": float(len(lens)),
                        "sum_m": round(sum(lens), 4),
                        "p50_m": round(sorted(lens)[len(lens) // 2], 4) if lens else 0.0,
                    },
                    area_stats_raw={
                        "net_area_sum_m2": round(sum(areas), 4),
                        "net_volume_sum_m3": round(sum(vols), 4),
                    },
                    storeys=storeys,
                    has_qto_pset=any(e.has_qto_pset for e in grp),
                )
            )

        views: list[ViewCluster] = []
        by_storey: dict[str, list[ExtractedIFCElement]] = defaultdict(list)
        for el in elements:
            by_storey[el.storey].append(el)
        for idx, (st_name, st_els) in enumerate(sorted(by_storey.items()), start=1):
            views.append(
                ViewCluster(
                    view_id=f"STOREY_{idx}",
                    view_type="MODEL_3D",
                    title=st_name,
                    bbox=extents,
                    entity_count=len(st_els),
                    detected_from="ifc_storey",
                    evidence_texts=[f"Elevation: {self._storeys.get(st_name)} m"] if st_name in self._storeys else [],
                )
            )

        spot_levels = [
            SpotLevelItem(
                raw_text=f"{st_name} ({elev} m)",
                elevation_value=elev,
                level_tag="IFC_STOREY",
                position=[0.0, 0.0],
                view_id=st_name,
            )
            for st_name, elev in sorted(self._storeys.items(), key=lambda kv: kv[1] or 0.0)
            if elev is not None
        ]
        sorted_elevs = sorted({lv.elevation_value for lv in spot_levels})
        deltas = [
            {
                "view_id": "IFC_MODEL",
                "from_level": sorted_elevs[i],
                "to_level": sorted_elevs[i + 1],
                "delta": round(sorted_elevs[i + 1] - sorted_elevs[i], 4),
            }
            for i in range(len(sorted_elevs) - 1)
            if (sorted_elevs[i + 1] - sorted_elevs[i]) > 0.1
        ]

        rooms_items = [
            RoomZoneItem(
                room_id=str(rm.get("room_id", "")),
                name=str(rm.get("name", "")),
                bbox=[float(x) for x in (rm.get("bbox") or [0.0, 0.0, 0.0, 0.0])],
                area_raw=float(rm.get("area_raw", 0.0)),
                perimeter_raw=float(rm.get("perimeter_raw", 0.0)),
                centroid=[float(x) for x in (rm.get("centroid") or [0.0, 0.0])],
                layer=str(rm.get("layer", "")),
            )
            for rm in self._rooms
        ]

        intel = DrawingIntelligence(
            spot_levels=spot_levels,
            inferred_level_deltas=deltas,
            rooms=rooms_items,
            unit_evidence={
                "insunits_name": (
                    "Meters (Normalized SI via ifcopenshell)"
                    if HAS_IFCOPENSHELL
                    else "Meters (Pure-Python STEP IFC parser)"
                ),
                "header_scale_to_m": 1.0,
                "ifc_schemas": sorted(set(self._schemas)),
                "suspected_header_mismatch": False,
            },
        )

        return CanonicalInspection(
            inspection_id=f"INSP-{uuid.uuid4().hex[:12].upper()}",
            engine_version=__version__,
            source_format="IFC_FEDERATED" if len(self.source_paths) > 1 else "IFC",
            source_files=[str(p) for p in self.source_paths],
            source_sha256=sha,
            conversion_info={
                "converter_used": "ifcopenshell_native" if HAS_IFCOPENSHELL else "pure_python_step_fallback",
                "extraction_backend": self.extraction_backend,
                "schemas": sorted(set(self._schemas)),
            },
            header_units=intel.unit_evidence,
            extents_bbox=extents,
            total_entities=len(elements),
            views=views,
            xrefs=[],
            layers_or_classes=profiles,
            defects=defects,
            intelligence=intel,
        )
