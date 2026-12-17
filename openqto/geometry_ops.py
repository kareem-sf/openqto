"""Deterministic 2D CAD geometry extraction, curve discretization, XCLIP, overlaps, gaps, and wall pairing."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

import ezdxf
from ezdxf import path as ezpath
from ezdxf.entities import DXFEntity, Insert
from ezdxf.math import Matrix44
from shapely.geometry import LineString, MultiLineString, MultiPolygon, Point, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.strtree import STRtree

from .arabic_text import safe_cad_identifier


@dataclass
class ExtractedGeomItem:
    handle: str
    root_handle: str
    layer: str
    dxftype: str
    geom_kind: str  # "curve_or_line", "closed_poly", "open_poly", "hatch", "block_ref", "acis_solid"
    geom: BaseGeometry | None
    raw_length: float = 0.0
    raw_area: float = 0.0
    is_closed: bool = False
    open_gap_raw: float = 0.0
    block_name: str = ""
    effective_block_name: str = ""
    block_scale: tuple[float, float, float] = (1.0, 1.0, 1.0)
    was_xclipped: bool = False
    attributes: dict[str, str] = field(default_factory=dict)


def resolve_effective_block_name(doc: ezdxf.document.Drawing, insert: Insert) -> str:
    """Resolves anonymous dynamic blocks (*U12, *U45) to their original canonical block name."""
    raw_name = safe_cad_identifier(insert.dxf.get("name", ""))
    if not raw_name.startswith("*U"):
        return raw_name

    try:
        blk_rec = doc.block_records.get(insert.dxf.name)
        if blk_rec is not None and blk_rec.has_xdata("AcDbBlockRepBTag"):
            tags = blk_rec.get_xdata("AcDbBlockRepBTag")
            for code, val in tags:
                if code == 1005 and val in doc.entitydb:
                    src_entity = doc.entitydb[val]
                    if hasattr(src_entity, "dxf") and hasattr(src_entity.dxf, "name"):
                        return safe_cad_identifier(src_entity.dxf.name)
    except Exception:
        pass

    try:
        for appid in ("AcDbBlockRepETag", "AcDbDynamicBlockTrueName"):
            if insert.has_xdata(appid):
                for code, val in insert.get_xdata(appid):
                    if code == 1000 and val:
                        return safe_cad_identifier(val)
                    if code == 1005 and val in doc.entitydb:
                        src_entity = doc.entitydb[val]
                        if hasattr(src_entity, "dxf") and hasattr(src_entity.dxf, "name"):
                            return safe_cad_identifier(src_entity.dxf.name)
    except Exception:
        pass

    return raw_name


def extract_xclip_polygon(doc: ezdxf.document.Drawing, insert: Insert) -> Polygon | None:
    """Extracts an active XCLIP (AcDbSpatialFilter) boundary polygon transformed into world space."""
    try:
        if not insert.has_extension_dict:
            return None
        xdict = insert.get_extension_dict()
        if "ACAD_FILTER" not in xdict:
            return None
        filter_dict = xdict["ACAD_FILTER"]
        if isinstance(filter_dict, str):
            filter_dict = doc.entitydb.get(filter_dict)
        if filter_dict is None or "SPATIAL" not in filter_dict:
            return None
        spatial = filter_dict["SPATIAL"]
        if isinstance(spatial, str):
            spatial = doc.entitydb.get(spatial)
        if spatial is None:
            return None

        clip_enabled = getattr(spatial.dxf, "clip_on", 1) if hasattr(spatial, "dxf") else 1
        if not clip_enabled:
            return None

        verts: list[tuple[float, float]] = []
        if hasattr(spatial, "boundary_vertices"):
            bv = list(spatial.boundary_vertices)
            if len(bv) == 2:
                x0, y0 = float(bv[0][0]), float(bv[0][1])
                x1, y1 = float(bv[1][0]), float(bv[1][1])
                verts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
            elif len(bv) >= 3:
                verts = [(float(v[0]), float(v[1])) for v in bv]

        if len(verts) < 3:
            return None

        m: Matrix44
        if hasattr(spatial, "transform_matrix"):
            try:
                m = spatial.transform_matrix() * insert.matrix44()
            except Exception:
                m = insert.matrix44()
        else:
            m = insert.matrix44()

        world_pts = []
        for vx, vy in verts:
            tx, ty, _ = m.transform((vx, vy, 0.0))
            world_pts.append((tx, ty))

        poly = Polygon(world_pts)
        if not poly.is_valid:
            poly = poly.buffer(0)
        if isinstance(poly, Polygon) and poly.area > 1e-9:
            return poly
    except Exception:
        return None
    return None


def _path_safe_sagitta(p: ezpath.Path, base_sagitta: float) -> float:
    """Computes a scale-safe flattening sagitta bounded by 0.2% of path bbox span so mm drawings never explode."""
    try:
        cbox = p.control_vertices()
        pts = list(cbox)
        if len(pts) >= 2:
            xs = [float(v.x) for v in pts]
            ys = [float(v.y) for v in pts]
            span = max(max(xs) - min(xs), max(ys) - min(ys))
            return max(base_sagitta, span * 2.5e-3, 1e-4)
    except Exception:
        pass
    return max(base_sagitta, 1e-3)


def entity_to_geometry(
    entity: DXFEntity,
    max_sagitta_raw: float = 0.001,
    inherited_layer: str | None = None,
    root_handle: str | None = None,
) -> ExtractedGeomItem | None:
    """Converts a primitive DXF entity into exact Shapely 2D geometry with bounded sagitta curve accuracy."""
    dxftype = entity.dxftype()
    raw_layer = safe_cad_identifier(entity.dxf.get("layer", "0"))
    layer = inherited_layer if (raw_layer == "0" and inherited_layer) else raw_layer
    handle = safe_cad_identifier(entity.dxf.get("handle", "")) or root_handle or "VIRTUAL"
    r_handle = root_handle or handle

    if dxftype in ("3DSOLID", "BODY", "REGION", "SURFACE", "EXTRUDEDSURFACE"):
        return ExtractedGeomItem(
            handle=handle,
            root_handle=r_handle,
            layer=layer,
            dxftype=dxftype,
            geom_kind="acis_solid",
            geom=None,
        )

    if dxftype == "LINE":
        s = entity.dxf.start
        e = entity.dxf.end
        p1, p2 = (float(s.x), float(s.y)), (float(e.x), float(e.y))
        if not (math.isfinite(p1[0]) and math.isfinite(p1[1]) and math.isfinite(p2[0]) and math.isfinite(p2[1])):
            return None
        dist = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
        if dist <= 1e-9:
            return None
        ls = LineString([p1, p2])
        return ExtractedGeomItem(
            handle=handle,
            root_handle=r_handle,
            layer=layer,
            dxftype=dxftype,
            geom_kind="curve_or_line",
            geom=ls,
            raw_length=dist,
        )

    if dxftype == "CIRCLE":
        c = entity.dxf.center
        r = abs(float(entity.dxf.radius))
        if r <= 1e-9 or not math.isfinite(r):
            return None
        p = ezpath.make_path(entity)
        sag = max(max_sagitta_raw, r * 4e-3, 1e-4)
        pts = [(float(v.x), float(v.y)) for v in p.flattening(distance=sag)]
        if len(pts) < 4:
            return None
        poly = Polygon(pts)
        if not poly.is_valid:
            poly = poly.buffer(0)
        return ExtractedGeomItem(
            handle=handle,
            root_handle=r_handle,
            layer=layer,
            dxftype=dxftype,
            geom_kind="closed_poly",
            geom=poly,
            raw_length=2.0 * math.pi * r,
            raw_area=math.pi * r * r,
            is_closed=True,
        )

    if dxftype in ("ARC", "ELLIPSE", "SPLINE"):
        try:
            p = ezpath.make_path(entity)
            sag = _path_safe_sagitta(p, max_sagitta_raw)
            if dxftype == "ARC":
                r = abs(float(entity.dxf.radius))
                sag = max(max_sagitta_raw, r * 4e-3, 1e-4)
            pts = [(float(v.x), float(v.y)) for v in p.flattening(distance=sag)]
            if len(pts) < 2:
                return None
            gap = math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1])
            is_closed_flag = bool(getattr(entity, "closed", False)) or (
                dxftype == "ELLIPSE"
                and abs(abs(entity.dxf.end_param - entity.dxf.start_param) - 2 * math.pi) < 1e-4
            )
            ls = LineString(pts)
            analytic_len = ls.length
            if dxftype == "ARC":
                r = abs(float(entity.dxf.radius))
                a0 = math.radians(float(entity.dxf.start_angle))
                a1 = math.radians(float(entity.dxf.end_angle))
                sweep = (a1 - a0) % (2.0 * math.pi)
                if sweep == 0.0:
                    sweep = 2.0 * math.pi
                analytic_len = r * sweep

            if (is_closed_flag or gap <= 1e-6) and len(pts) >= 4:
                poly = Polygon(pts)
                if not poly.is_valid:
                    poly = poly.buffer(0)
                if not poly.is_empty and poly.area > 1e-9:
                    return ExtractedGeomItem(
                        handle=handle,
                        root_handle=r_handle,
                        layer=layer,
                        dxftype=dxftype,
                        geom_kind="closed_poly",
                        geom=poly,
                        raw_length=analytic_len,
                        raw_area=poly.area,
                        is_closed=True,
                    )
            return ExtractedGeomItem(
                handle=handle,
                root_handle=r_handle,
                layer=layer,
                dxftype=dxftype,
                geom_kind="curve_or_line",
                geom=ls,
                raw_length=analytic_len,
                is_closed=False,
                open_gap_raw=gap if len(pts) >= 3 else 0.0,
            )
        except Exception:
            return None

    if dxftype in ("LWPOLYLINE", "POLYLINE"):
        if dxftype == "POLYLINE" and (getattr(entity, 'is_polygon_mesh', False) or getattr(entity, 'is_poly_face_mesh', False)):
            return None
        try:
            p = ezpath.make_path(entity)
            sag = _path_safe_sagitta(p, max_sagitta_raw)
            pts = [(float(v.x), float(v.y)) for v in p.flattening(distance=sag)]
            clean_pts: list[tuple[float, float]] = []
            for pt in pts:
                if not (math.isfinite(pt[0]) and math.isfinite(pt[1])):
                    continue
                if not clean_pts or math.hypot(pt[0] - clean_pts[-1][0], pt[1] - clean_pts[-1][1]) > 1e-8:
                    clean_pts.append(pt)
            if len(clean_pts) < 2:
                return None

            is_flag_closed = bool(entity.closed)
            start_end_dist = math.hypot(
                clean_pts[-1][0] - clean_pts[0][0],
                clean_pts[-1][1] - clean_pts[0][1],
            )
            geom_closed = is_flag_closed or (len(clean_pts) >= 4 and start_end_dist <= 1e-6)

            if geom_closed:
                ring = list(clean_pts)
                if math.hypot(ring[-1][0] - ring[0][0], ring[-1][1] - ring[0][1]) > 1e-8:
                    ring.append(ring[0])
                if len(ring) >= 4:
                    ls = LineString(ring)
                    poly = Polygon(ring)
                    if not poly.is_valid:
                        poly = poly.buffer(0)
                    if not poly.is_empty and poly.area > 1e-9:
                        return ExtractedGeomItem(
                            handle=handle,
                            root_handle=r_handle,
                            layer=layer,
                            dxftype=dxftype,
                            geom_kind="closed_poly",
                            geom=poly,
                            raw_length=ls.length,
                            raw_area=poly.area,
                            is_closed=True,
                            open_gap_raw=0.0,
                        )
            ls = LineString(clean_pts)
            gap = start_end_dist if len(clean_pts) >= 3 else 0.0
            return ExtractedGeomItem(
                handle=handle,
                root_handle=r_handle,
                layer=layer,
                dxftype=dxftype,
                geom_kind="open_poly" if len(clean_pts) >= 3 else "curve_or_line",
                geom=ls,
                raw_length=ls.length,
                raw_area=0.0,
                is_closed=False,
                open_gap_raw=gap,
            )
        except Exception:
            return None

    if dxftype == "HATCH":
        try:
            paths = list(ezpath.from_hatch(entity))
            if not paths:
                return None
            rings: list[Polygon] = []
            for hp in paths[:60]:
                sag = _path_safe_sagitta(hp, max_sagitta_raw)
                pts = [(float(v.x), float(v.y)) for v in hp.flattening(distance=sag)]
                if len(pts) >= 3:
                    poly = Polygon(pts)
                    if not poly.is_valid:
                        poly = poly.buffer(0)
                    if not poly.is_empty and poly.area > 1e-9:
                        if isinstance(poly, Polygon):
                            rings.append(poly)
                        elif isinstance(poly, MultiPolygon):
                            rings.extend(list(poly.geoms))
            if not rings:
                return None
            rings.sort(key=lambda g: g.area, reverse=True)
            acc: BaseGeometry = rings[0]
            for sub in rings[1:25]:
                if acc.contains(sub.representative_point()):
                    acc = acc.difference(sub)
                else:
                    acc = acc.union(sub)
            if acc.is_empty or acc.area <= 1e-9:
                return None
            return ExtractedGeomItem(
                handle=handle,
                root_handle=r_handle,
                layer=layer,
                dxftype=dxftype,
                geom_kind="hatch",
                geom=acc,
                raw_length=acc.length,
                raw_area=acc.area,
                is_closed=True,
            )
        except Exception:
            return None

    return None


def expand_insert_recursive(
    doc: ezdxf.document.Drawing,
    insert: Insert,
    max_sagitta_raw: float = 0.001,
    depth: int = 0,
    max_depth: int = 4,
    inherited_layer: str | None = None,
    root_handle: str | None = None,
    active_clip: Polygon | None = None,
) -> tuple[list[ExtractedGeomItem], ExtractedGeomItem]:
    """Expands nested and non-uniformly scaled INSERT blocks while applying exact XCLIP clipping."""
    handle = safe_cad_identifier(insert.dxf.get("handle", "")) or "VIRTUAL_INS"
    r_handle = root_handle or handle
    raw_layer = safe_cad_identifier(insert.dxf.get("layer", "0"))
    eff_layer = inherited_layer if (raw_layer == "0" and inherited_layer) else raw_layer

    eff_name = resolve_effective_block_name(doc, insert)
    sx = float(insert.dxf.get("xscale", 1.0))
    sy = float(insert.dxf.get("yscale", 1.0))
    sz = float(insert.dxf.get("zscale", 1.0))
    ins_pt = insert.dxf.insert

    attrs: dict[str, str] = {}
    try:
        for att in insert.attribs:
            tag = safe_cad_identifier(att.dxf.get("tag", "")).strip()
            val = safe_cad_identifier(att.dxf.get("text", "")).strip()
            if tag:
                attrs[tag] = val
    except Exception:
        pass

    local_clip = extract_xclip_polygon(doc, insert)
    combined_clip = active_clip
    if local_clip is not None:
        combined_clip = local_clip if combined_clip is None else combined_clip.intersection(local_clip)

    block_ref_item = ExtractedGeomItem(
        handle=handle,
        root_handle=r_handle,
        layer=eff_layer,
        dxftype="INSERT",
        geom_kind="block_ref",
        geom=Point(float(ins_pt.x), float(ins_pt.y)),
        block_name=safe_cad_identifier(insert.dxf.get("name", "")),
        effective_block_name=eff_name,
        block_scale=(sx, sy, sz),
        was_xclipped=combined_clip is not None,
        attributes=attrs,
    )

    if depth >= max_depth:
        return [], block_ref_item

    children: list[ExtractedGeomItem] = []
    try:
        for ve in insert.virtual_entities():
            vtype = ve.dxftype()
            if vtype == "INSERT":
                sub_children, sub_ref = expand_insert_recursive(
                    doc=doc,
                    insert=ve,
                    max_sagitta_raw=max_sagitta_raw,
                    depth=depth + 1,
                    max_depth=max_depth,
                    inherited_layer=eff_layer,
                    root_handle=r_handle,
                    active_clip=combined_clip,
                )
                if combined_clip is None or (sub_ref.geom and combined_clip.intersects(sub_ref.geom)):
                    children.append(sub_ref)
                children.extend(sub_children)
            else:
                item = entity_to_geometry(
                    ve,
                    max_sagitta_raw=max_sagitta_raw,
                    inherited_layer=eff_layer,
                    root_handle=r_handle,
                )
                if item is None:
                    continue
                if combined_clip is not None and item.geom is not None:
                    clipped = item.geom.intersection(combined_clip)
                    if clipped.is_empty:
                        continue
                    item.geom = clipped
                    item.was_xclipped = True
                    if item.geom_kind in ("closed_poly", "hatch"):
                        item.raw_area = clipped.area
                        item.raw_length = clipped.length
                    else:
                        item.raw_length = clipped.length
                children.append(item)
    except Exception:
        pass

    return children, block_ref_item


@dataclass
class OverlapAnalysis:
    raw_total_length: float
    deduplicated_length: float
    overlap_excess_length: float
    overlapping_handles: list[str]
    merged_segments: list[LineString]


def analyze_and_deduplicate_lines(
    items: list[ExtractedGeomItem],
    collinear_tol: float = 1e-3,
) -> OverlapAnalysis:
    """Detects exact and partial collinear overlapping segments and computes true merged length."""
    segments: list[tuple[tuple[float, float], tuple[float, float], str]] = []
    raw_total = 0.0

    for it in items:
        if it.geom is None:
            continue
        geoms: list[LineString] = []
        if isinstance(it.geom, LineString):
            geoms.append(it.geom)
        elif isinstance(it.geom, MultiLineString):
            geoms.extend(list(it.geom.geoms))
        elif isinstance(it.geom, Polygon):
            geoms.append(LineString(it.geom.exterior.coords))
        for ls in geoms:
            coords = list(ls.coords)
            for i in range(len(coords) - 1):
                p1 = (float(coords[i][0]), float(coords[i][1]))
                p2 = (float(coords[i + 1][0]), float(coords[i + 1][1]))
                seg_len = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
                if seg_len > 1e-7:
                    raw_total += seg_len
                    segments.append((p1, p2, it.root_handle))

    if not segments:
        return OverlapAnalysis(0.0, 0.0, 0.0, [], [])

    angle_tol = 1e-3
    buckets: dict[tuple[int, int], list[tuple[float, float, str, float, float, float, float]]] = defaultdict(list)

    for p1, p2, h in segments:
        dx = p2[0] - p1[0]
        dy = p2[1] - p1[1]
        theta = math.atan2(dy, dx) % math.pi
        if abs(theta - math.pi) < angle_tol:
            theta = 0.0
        ux, uy = math.cos(theta), math.sin(theta)
        rho = -p1[0] * uy + p1[1] * ux
        t1 = p1[0] * ux + p1[1] * uy
        t2 = p2[0] * ux + p2[1] * uy
        tmin, tmax = (t1, t2) if t1 <= t2 else (t2, t1)

        a_bin = int(round(theta / angle_tol))
        r_bin = int(round(rho / max(collinear_tol, 1e-6)))
        buckets[(a_bin, r_bin)].append((tmin, tmax, h, ux, uy, rho, theta))

    dedup_total = 0.0
    overlap_handles: set[str] = set()
    merged_lines: list[LineString] = []

    for entries in buckets.values():
        entries.sort(key=lambda x: (x[0], -x[1]))
        cur_s, cur_e, cur_h, ux, uy, rho, _ = entries[0]
        bx, by = -rho * uy, rho * ux

        for nxt in entries[1:]:
            ns, ne, nh, _, _, _, _ = nxt
            if ns < cur_e - max(collinear_tol, 1e-5):
                overlap_amt = min(cur_e, ne) - ns
                if overlap_amt > max(collinear_tol * 2.0, 1e-4):
                    overlap_handles.add(cur_h)
                    overlap_handles.add(nh)
                if ne > cur_e:
                    cur_e = ne
            else:
                dedup_total += cur_e - cur_s
                merged_lines.append(
                    LineString([(bx + cur_s * ux, by + cur_s * uy), (bx + cur_e * ux, by + cur_e * uy)])
                )
                cur_s, cur_e, cur_h = ns, ne, nh

        dedup_total += cur_e - cur_s
        merged_lines.append(
            LineString([(bx + cur_s * ux, by + cur_s * uy), (bx + cur_e * ux, by + cur_e * uy)])
        )

    excess = max(0.0, raw_total - dedup_total)
    return OverlapAnalysis(
        raw_total_length=raw_total,
        deduplicated_length=dedup_total,
        overlap_excess_length=excess,
        overlapping_handles=sorted(overlap_handles),
        merged_segments=merged_lines,
    )


@dataclass
class PairedWallResult:
    centerline_length: float
    paired_segments_length: float
    unpaired_segments_length: float
    detected_thicknesses: list[float]
    pair_ratio: float


def compute_paired_wall_centerlines(
    segments: list[LineString],
    min_thickness_raw: float,
    max_thickness_raw: float,
) -> PairedWallResult:
    """Pairs parallel double-line CAD wall segments within [min_thk, max_thk] to extract true centerline length."""
    if not segments:
        return PairedWallResult(0.0, 0.0, 0.0, [], 0.0)

    angle_tol = 2e-3
    by_angle: dict[int, list[tuple[float, float, float, float, float, int]]] = defaultdict(list)
    seg_lengths: list[float] = []

    for idx, ls in enumerate(segments):
        c = list(ls.coords)
        p1, p2 = c[0], c[-1]
        dx, dy = p2[0] - p1[0], p2[1] - p1[1]
        slen = math.hypot(dx, dy)
        seg_lengths.append(slen)
        if slen <= 1e-6:
            continue
        theta = math.atan2(dy, dx) % math.pi
        if abs(theta - math.pi) < angle_tol:
            theta = 0.0
        ux, uy = math.cos(theta), math.sin(theta)
        rho = -p1[0] * uy + p1[1] * ux
        t1 = p1[0] * ux + p1[1] * uy
        t2 = p2[0] * ux + p2[1] * uy
        tmin, tmax = (t1, t2) if t1 <= t2 else (t2, t1)
        by_angle[int(round(theta / angle_tol))].append((rho, tmin, tmax, ux, uy, idx))

    total_raw_len = sum(seg_lengths)
    if total_raw_len <= 1e-9:
        return PairedWallResult(0.0, 0.0, 0.0, [], 0.0)

    consumed: dict[int, float] = defaultdict(float)
    centerline_acc = 0.0
    thicknesses: list[float] = []

    for group in by_angle.values():
        group.sort(key=lambda x: x[0])
        n = len(group)
        for i in range(n):
            rho_i, s_i, e_i, _, _, idx_i = group[i]
            len_i = e_i - s_i
            if consumed[idx_i] >= len_i * 0.95:
                continue
            best_j = -1
            best_overlap = 0.0
            best_dist = 0.0
            for j in range(i + 1, n):
                rho_j, s_j, e_j, _, _, idx_j = group[j]
                dist = abs(rho_j - rho_i)
                if dist < min_thickness_raw:
                    continue
                if dist > max_thickness_raw:
                    break
                len_j = e_j - s_j
                if consumed[idx_j] >= len_j * 0.95:
                    continue
                ov = min(e_i, e_j) - max(s_i, s_j)
                if ov > max(min_thickness_raw * 0.5, 1e-4) and ov > best_overlap:
                    best_overlap = ov
                    best_j = j
                    best_dist = dist
            if best_j != -1:
                _, s_j, e_j, _, _, idx_j = group[best_j]
                avail_i = max(0.0, seg_lengths[idx_i] - consumed[idx_i])
                avail_j = max(0.0, seg_lengths[idx_j] - consumed[idx_j])
                paired_span = min(best_overlap, avail_i, avail_j)
                if paired_span > 1e-5:
                    # QS Mean-Girth Corner Rule (NRM2/POMI): when outer wall face overhangs inner face at L-corners
                    # by <= 2.5 * wall_thickness, true centerline length is the mean of the two paired face spans!
                    overhang_i = max(0.0, avail_i - paired_span)
                    overhang_j = max(0.0, avail_j - paired_span)
                    use_i = paired_span + (overhang_i if overhang_i <= 2.5 * best_dist else 0.0)
                    use_j = paired_span + (overhang_j if overhang_j <= 2.5 * best_dist else 0.0)
                    consumed[idx_i] += use_i
                    consumed[idx_j] += use_j
                    centerline_acc += 0.5 * (use_i + use_j)
                    thicknesses.append(round(best_dist, 4))

    paired_both_faces = sum(consumed.values())
    median_thk = sorted(thicknesses)[len(thicknesses) // 2] if thicknesses else 0.0
    unpaired_run = 0.0
    for idx, slen in enumerate(seg_lengths):
        rem = max(0.0, slen - consumed[idx])
        if rem > 1e-5:
            if median_thk > 0 and abs(rem - median_thk) <= median_thk * 0.20:
                continue
            unpaired_run += rem

    return PairedWallResult(
        centerline_length=centerline_acc + unpaired_run,
        paired_segments_length=centerline_acc,
        unpaired_segments_length=unpaired_run,
        detected_thicknesses=sorted(set(round(t, 3) for t in thicknesses))[:8],
        pair_ratio=round(min(1.0, paired_both_faces / total_raw_len), 4),
    )


def detect_hatch_boundary_duplicates(
    hatches: list[ExtractedGeomItem],
    polys: list[ExtractedGeomItem],
    iou_threshold: float = 0.90,
) -> list[tuple[str, str, float]]:
    """Finds (hatch_handle, poly_handle, iou) pairs occupying the exact same area on a layer."""
    valid_polys = [p for p in polys if p.geom is not None and p.raw_area > 1e-7]
    valid_hatches = [h for h in hatches if h.geom is not None and h.raw_area > 1e-7]
    if not valid_polys or not valid_hatches:
        return []

    tree = STRtree([p.geom for p in valid_polys])
    duplicates: list[tuple[str, str, float]] = []

    for h in valid_hatches:
        cand_indices = tree.query(h.geom)
        for idx in cand_indices:
            p = valid_polys[int(idx)]
            try:
                inter = h.geom.intersection(p.geom).area
                if inter <= 0.0:
                    continue
                union = h.geom.area + p.geom.area - inter
                iou = inter / union if union > 0 else 0.0
                if iou >= iou_threshold:
                    duplicates.append((h.root_handle, p.root_handle, round(iou, 4)))
            except Exception:
                continue
    return duplicates
