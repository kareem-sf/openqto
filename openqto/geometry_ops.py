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

from ._geom_compat import (
    HAS_SHAPELY,
    BaseGeometry,
    LineString,
    MultiLineString,
    MultiPolygon,
    Point,
    Polygon,
    STRtree,
    box,
)
from .arabic_text import decode_cad_text, safe_cad_identifier

if HAS_SHAPELY:
    try:
        from shapely import get_coordinates as _shp_get_coordinates  # type: ignore[import-not-found]
        from shapely import get_num_points as _shp_get_num_points  # type: ignore[import-not-found]
    except Exception:
        _shp_get_coordinates = None
        _shp_get_num_points = None
else:
    _shp_get_coordinates = None
    _shp_get_num_points = None


def _fast_linestring_endpoints(segments: list[LineString]) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Extracts (start, end) 2D coordinates for a list of LineStrings in one C pass when Shapely 2 is active."""
    if not segments:
        return []
    if _shp_get_coordinates is not None and _shp_get_num_points is not None and len(segments) >= 64:
        try:
            out: list[tuple[tuple[float, float], tuple[float, float]]] = []
            chunk_sz = 4096
            for start in range(0, len(segments), chunk_sz):
                seg_chunk = segments[start : start + chunk_sz]
                counts = _shp_get_num_points(seg_chunk)
                coords = _shp_get_coordinates(seg_chunk)
                offset = 0
                for cnt in counts:
                    c_int = int(cnt)
                    if c_int >= 2:
                        p1 = (float(coords[offset, 0]), float(coords[offset, 1]))
                        p2 = (float(coords[offset + c_int - 1, 0]), float(coords[offset + c_int - 1, 1]))
                    else:
                        p1 = p2 = (0.0, 0.0)
                    out.append((p1, p2))
                    offset += c_int
                del coords, counts
            return out
        except Exception:
            pass
    out_fb: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for ls in segments:
        c = list(ls.coords)
        if len(c) >= 2:
            out_fb.append(((float(c[0][0]), float(c[0][1])), (float(c[-1][0]), float(c[-1][1]))))
        else:
            out_fb.append(((0.0, 0.0), (0.0, 0.0)))
    return out_fb


@dataclass(slots=True)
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
    codepage = str(doc.header.get("$DWGCODEPAGE", "ANSI_1252"))
    try:
        for att in insert.attribs:
            tag = safe_cad_identifier(att.dxf.get("tag", "")).strip()
            raw_val = att.dxf.get("text", "")
            val = decode_cad_text(str(raw_val), dwg_codepage=codepage).text.strip() if raw_val else ""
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

        a_bin = round(theta / angle_tol)
        r_bin = round(rho / max(collinear_tol, 1e-6))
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
                cur_e = max(cur_e, ne)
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
    paired_geoms: list[LineString] = field(default_factory=list)
    bridged_dash_segments: int = 0
    bridged_gap_length: float = 0.0


def bridge_periodic_dashed_segments(
    segments: list[LineString],
    *,
    max_gap_raw: float,
    collinear_tol: float = 1e-3,
) -> tuple[list[LineString], int, float]:
    """Bridges periodic collinear dashed runs (e.g. overhead dashed double-line beams) into continuous segments.

    Only bridges runs of >= 3 consecutive short dashes along the same collinear ray separated by uniform small gaps
    (gap <= min(max_gap_raw, 1.6 * median_dash_len) and gap CV <= 0.42), preserving genuine structural openings/doorways.
    """
    if len(segments) < 3 or max_gap_raw <= 1e-6:
        return segments, 0, 0.0

    angle_tol = 2e-3
    rho_tol = max(collinear_tol * 4.0, 1e-3)
    buckets: dict[tuple[int, int], list[tuple[float, float, float, float, float, float, int]]] = defaultdict(list)
    passthrough: list[LineString] = []

    for idx, ls in enumerate(segments):
        coords = list(ls.coords)
        if len(coords) != 2:
            passthrough.append(ls)
            continue
        p1, p2 = coords[0], coords[1]
        dx, dy = p2[0] - p1[0], p2[1] - p1[1]
        slen = math.hypot(dx, dy)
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
        buckets[(round(theta / angle_tol), round(rho / rho_tol))].append((tmin, tmax, rho, ux, uy, slen, idx))

    out_segs: list[LineString] = list(passthrough)
    bridged_count = 0
    bridged_gap_acc = 0.0

    for entries in buckets.values():
        if len(entries) < 3:
            for e in entries:
                out_segs.append(segments[e[6]])
            continue
        entries.sort(key=lambda x: x[0])
        # Partition into candidate dashed runs of consecutive short collinear segments separated by <= max_gap_raw
        n_e = len(entries)
        i = 0
        while i < n_e:
            run = [entries[i]]
            j = i + 1
            while j < n_e:
                prev_e = run[-1]
                cur_e = entries[j]
                gap = cur_e[0] - prev_e[1]
                cur_len = cur_e[5]
                prev_len = prev_e[5]
                # Require dash-like short segments and gap within both max_gap_raw and <= 1.65x adjacent dash lengths
                if (
                    0.0 <= gap <= max_gap_raw
                    and gap <= 1.65 * max(prev_len, cur_len)
                    and max(prev_len, cur_len) <= max_gap_raw * 4.5
                ):
                    run.append(cur_e)
                    j += 1
                else:
                    break

            did_bridge = False
            if len(run) >= 4:
                dlens = sorted(r[5] for r in run)
                gaps = [max(0.0, run[k + 1][0] - run[k][1]) for k in range(len(run) - 1)]
                pos_gaps = [g for g in gaps if g > 1e-6]
                med_d = dlens[len(dlens) // 2]
                if len(pos_gaps) >= 3 and med_d > 1e-6:
                    mean_g = sum(pos_gaps) / len(pos_gaps)
                    # Verify periodic dash-gap cadence (uniform gap spacing & uniform dash lengths, not random fragments!)
                    var_g = sum((g - mean_g) ** 2 for g in pos_gaps) / len(pos_gaps)
                    cv_g = math.sqrt(var_g) / max(mean_g, 1e-9)
                    dash_ratio = dlens[-1] / max(dlens[0], 1e-9)
                    if cv_g <= 0.42 and dash_ratio <= 3.0 and mean_g <= 1.5 * med_d:
                        ux = run[0][3]
                        uy = run[0][4]
                        rho_m = sum(r[2] for r in run) / len(run)
                        t_start = run[0][0]
                        t_end = max(r[1] for r in run)
                        sp = (t_start * ux - rho_m * uy, t_start * uy + rho_m * ux)
                        ep = (t_end * ux - rho_m * uy, t_end * uy + rho_m * ux)
                        out_segs.append(LineString([sp, ep]))
                        bridged_count += len(run)
                        bridged_gap_acc += sum(pos_gaps)
                        did_bridge = True
            if not did_bridge:
                for r in run:
                    out_segs.append(segments[r[6]])
            i = j

    return out_segs, bridged_count, bridged_gap_acc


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
    endpoints = _fast_linestring_endpoints(segments)

    for idx, (p1, p2) in enumerate(endpoints):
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
        by_angle[round(theta / angle_tol)].append((rho, tmin, tmax, ux, uy, idx))

    total_raw_len = sum(seg_lengths)
    if total_raw_len <= 1e-9:
        return PairedWallResult(0.0, 0.0, 0.0, [], 0.0)

    consumed: dict[int, float] = defaultdict(float)
    centerline_acc = 0.0
    thicknesses: list[float] = []

    for group in by_angle.values():
        group.sort(key=lambda x: x[0])
        n = len(group)

        # Stage A: Periodic Parallel Hatch / Decking / Stair-Tread Rejection (zero-hardcode!)
        # A periodic array of >= 5 equally-spaced parallel overlapping lines (CV < 0.25, spacing <= max_thickness)
        # is decking planks, roof battens, linear hatching, or stair treads - NEVER double-line walls!
        hatch_excluded: set[int] = set()
        if n >= 5:
            # Find chains along ascending rho that overlap longitudinally with their predecessor
            visited_chain: set[int] = set()
            for start_i in range(n):
                if start_i in visited_chain:
                    continue
                chain = [start_i]
                gaps: list[float] = []
                cur = start_i
                for nxt in range(start_i + 1, n):
                    rho_c, sc, ec, _, _, _ = group[cur]
                    rho_n, sn, en, _, _, _ = group[nxt]
                    d_cn = rho_n - rho_c
                    if d_cn > max_thickness_raw:
                        break
                    if d_cn < min_thickness_raw * 0.45:
                        continue
                    ov_cn = min(ec, en) - max(sc, sn)
                    min_l = min(ec - sc, en - sn)
                    if min_l > 1e-5 and ov_cn >= min_l * 0.60:
                        chain.append(nxt)
                        gaps.append(d_cn)
                        cur = nxt
                if len(chain) >= 5 and gaps:
                    mean_g = sum(gaps) / len(gaps)
                    if mean_g >= min_thickness_raw * 0.5:
                        var_g = sum((g - mean_g) ** 2 for g in gaps) / len(gaps)
                        cv_g = math.sqrt(var_g) / mean_g
                        if cv_g <= 0.22:
                            for ci in chain:
                                hatch_excluded.add(group[ci][5])
                                visited_chain.add(ci)

        # Stage B: Nearest-First Mutual Optimal Pairing (pairs tightest true wall/pipe faces first so adjacent
        # parallel pipes or double walls never steal each other's opposite face!)
        cand_pairs: list[tuple[float, float, int, int]] = []
        for i in range(n):
            rho_i, s_i, e_i, _, _, idx_i = group[i]
            if idx_i in hatch_excluded:
                continue
            for j in range(i + 1, n):
                rho_j, s_j, e_j, _, _, idx_j = group[j]
                if idx_j in hatch_excluded:
                    continue
                dist = abs(rho_j - rho_i)
                if dist < min_thickness_raw:
                    continue
                if dist > max_thickness_raw:
                    break
                ov = min(e_i, e_j) - max(s_i, s_j)
                if ov > max(min_thickness_raw * 0.5, 1e-4):
                    cand_pairs.append((dist, -ov, i, j))
        cand_pairs.sort(key=lambda t: (t[0], t[1]))

        # Stage C: Track generated centerlines per angle group to collapse 4-line cavity-wall double counting!
        # (e.g., outer brick leaf + 100mm cavity + inner block leaf -> 2 parallel paired leaves within 0.55*max_thk collapse to 1x!)
        emitted_centerlines: list[tuple[float, float, float]] = []  # (rho_mid, s_mid, e_mid)
        cavity_band = max(min_thickness_raw * 1.5, max_thickness_raw * 0.55)

        for dist, neg_ov, i, j in cand_pairs:
            rho_i, s_i, e_i, _, _, idx_i = group[i]
            rho_j, s_j, e_j, _, _, idx_j = group[j]
            len_i = e_i - s_i
            len_j = e_j - s_j
            if consumed[idx_i] >= len_i * 0.95 or consumed[idx_j] >= len_j * 0.95:
                continue
            avail_i = max(0.0, seg_lengths[idx_i] - consumed[idx_i])
            avail_j = max(0.0, seg_lengths[idx_j] - consumed[idx_j])
            ov_span = -neg_ov
            paired_span = min(ov_span, avail_i, avail_j)
            if paired_span <= 1e-5:
                continue
            # QS Mean-Girth Corner Rule (NRM2/POMI)
            overhang_i = max(0.0, avail_i - paired_span)
            overhang_j = max(0.0, avail_j - paired_span)
            use_i = paired_span + (overhang_i if overhang_i <= 2.5 * dist else 0.0)
            use_j = paired_span + (overhang_j if overhang_j <= 2.5 * dist else 0.0)
            cl_add = 0.5 * (use_i + use_j)

            # Cavity-wall deduplication: check if this centerline overlaps an already-emitted parallel centerline
            # within cavity_band (only collapse when both faces have wall-like spacing, not two distinct parallel pipes
            # whose center-to-center distance exceeds cavity_band).
            rho_mid = 0.5 * (rho_i + rho_j)
            s_ov = max(s_i, s_j)
            e_ov = min(e_i, e_j)
            dup_intervals: list[tuple[float, float]] = []
            for prev_rho, prev_s, prev_e in emitted_centerlines:
                if abs(prev_rho - rho_mid) <= cavity_band:
                    ds = max(s_ov, prev_s)
                    de = min(e_ov, prev_e)
                    if de > ds + 1e-5:
                        dup_intervals.append((ds, de))
            dup_len = 0.0
            if dup_intervals:
                dup_intervals.sort()
                cs, ce = dup_intervals[0]
                for ns, ne in dup_intervals[1:]:
                    if ns <= ce:
                        ce = max(ce, ne)
                    else:
                        dup_len += ce - cs
                        cs, ce = ns, ne
                dup_len += ce - cs

            consumed[idx_i] += use_i
            consumed[idx_j] += use_j
            net_cl = max(0.0, cl_add - dup_len)
            centerline_acc += net_cl
            if net_cl > 1e-5:
                thicknesses.append(round(dist, 4))
                emitted_centerlines.append((rho_mid, s_ov, e_ov))

    paired_both_faces = sum(consumed.values())
    median_thk = sorted(thicknesses)[len(thicknesses) // 2] if thicknesses else 0.0
    unpaired_run = 0.0
    for idx, slen in enumerate(seg_lengths):
        rem = max(0.0, slen - consumed[idx])
        if rem > 1e-5:
            if median_thk > 0 and abs(rem - median_thk) <= median_thk * 0.20:
                continue
            unpaired_run += rem

    paired_geoms = [segments[idx] for idx, slen in enumerate(seg_lengths) if consumed[idx] > 1e-5 and slen > 1e-6]

    return PairedWallResult(
        centerline_length=centerline_acc + unpaired_run,
        paired_segments_length=centerline_acc,
        unpaired_segments_length=unpaired_run,
        detected_thicknesses=sorted({round(t, 3) for t in thicknesses})[:8],
        pair_ratio=round(min(1.0, paired_both_faces / total_raw_len), 4),
        paired_geoms=paired_geoms,
    )


def isoperimetric_ribbon_ratio(poly: Polygon) -> float:
    """Scale-invariant ribbon discriminant rho_iso = 16*A / P^2 (Circle=1.273, Square=1.0, Wall ribbon<=0.82)."""
    if poly is None or poly.is_empty:
        return 0.0
    perim = float(poly.length)
    area = float(poly.area)
    if perim <= 1e-9 or area <= 1e-12:
        return 0.0
    return (16.0 * area) / (perim * perim)


def assemble_compound_polygon(rings: list[Polygon], *, even_odd: bool = False) -> list[Polygon]:
    """Resolves multi-subpath filled shapes (outer shells + interior cutouts/holes) into valid Polygons.

    Prevents stairwell/shaft/hollow-wall cutouts from being added as positive area (+2*A_hole bug).
    """
    valid: list[Polygon] = []
    for p in rings:
        if p is None or p.is_empty:
            continue
        if not p.is_valid:
            p = p.buffer(0)
        if p.geom_type == "Polygon" and p.area > 1e-9:
            valid.append(p)
        elif p.geom_type == "MultiPolygon":
            valid.extend(sub for sub in p.geoms if sub.area > 1e-9)
    if not valid:
        return []
    if len(valid) == 1:
        return valid

    valid.sort(key=lambda p: p.area, reverse=True)
    if even_odd:
        acc: Any = valid[0]
        for nxt in valid[1:]:
            try:
                acc = acc.symmetric_difference(nxt)
            except Exception:
                continue
        if acc is None or acc.is_empty:
            return []
        if acc.geom_type == "Polygon":
            return [acc] if acc.area > 1e-9 else []
        if acc.geom_type == "MultiPolygon":
            return [sub for sub in acc.geoms if sub.area > 1e-9]
        if acc.geom_type == "GeometryCollection":
            return [sub for sub in acc.geoms if sub.geom_type == "Polygon" and sub.area > 1e-9]
        return []

    # Non-zero / containment-parity hole subtraction (outer rings minus contained inner cutouts, supporting islands)
    depths: list[int] = [0] * len(valid)
    for i in range(len(valid)):
        pt = valid[i].representative_point()
        d = 0
        for j in range(i):
            if valid[j].area > valid[i].area * 1.01 and valid[j].contains(pt):
                d += 1
        depths[i] = d

    acc_nz: Any = None
    for i, poly in enumerate(valid):
        try:
            if depths[i] % 2 == 0:
                acc_nz = poly if acc_nz is None else acc_nz.union(poly)
            elif acc_nz is not None:
                acc_nz = acc_nz.difference(poly)
        except Exception:
            continue
    if acc_nz is None or acc_nz.is_empty:
        return []
    if acc_nz.geom_type == "Polygon":
        return [acc_nz] if acc_nz.area > 1e-9 else []
    if acc_nz.geom_type == "MultiPolygon":
        return [sub for sub in acc_nz.geoms if sub.area > 1e-9]
    if acc_nz.geom_type == "GeometryCollection":
        return [sub for sub in acc_nz.geoms if sub.geom_type == "Polygon" and sub.area > 1e-9]
    return []


def decompose_overlapping_polygons(
    items: list[ExtractedGeomItem],
    *,
    precedence: str = "compact_first",
) -> list[tuple[ExtractedGeomItem, Any, Any | None, float, list[str]]]:
    """Conservation-of-area decomposition for overlapping closed polygons (e.g. beam-column intersections).

    Preserves 1 auditable row per polygon while ensuring sum(net_area) == Area(Union(all_polygons)) exactly.
    Returns list of (item, net_geom, deducted_geom_or_None, deducted_area_raw, peer_handles) in original order.
    """
    n = len(items)
    if n == 0:
        return []

    clean_polys: list[Any] = []
    for it in items:
        g = it.geom
        if g is None or g.is_empty:
            clean_polys.append(None)
            continue
        if not g.is_valid:
            try:
                g = g.buffer(0)
            except Exception:
                pass
        clean_polys.append(g if (g is not None and not g.is_empty and g.area > 1e-9) else None)

    valid_idxs = [i for i, g in enumerate(clean_polys) if g is not None]
    if len(valid_idxs) <= 1:
        return [(it, clean_polys[i] or it.geom, None, 0.0, []) for i, it in enumerate(items)]

    # Build connected components of strictly overlapping polygons via STRtree
    tree = STRtree([clean_polys[i] for i in valid_idxs])
    parent = {i: i for i in valid_idxs}

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union_id(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    for _pos_i, orig_i in enumerate(valid_idxs):
        pi = clean_polys[orig_i]
        for cand_pos in tree.query(pi):
            orig_j = valid_idxs[int(cand_pos)]
            if orig_j <= orig_i:
                continue
            pj = clean_polys[orig_j]
            try:
                inter = pi.intersection(pj)
                if not inter.is_empty and inter.area > 1e-6 * min(pi.area, pj.area):
                    _union_id(orig_i, orig_j)
            except Exception:
                continue

    comps: dict[int, list[int]] = defaultdict(list)
    for orig_i in valid_idxs:
        comps[_find(orig_i)].append(orig_i)

    results: dict[int, tuple[ExtractedGeomItem, Any, Any | None, float, list[str]]] = {}
    for i, it in enumerate(items):
        if clean_polys[i] is None:
            results[i] = (it, it.geom, None, 0.0, [])

    for comp in comps.values():
        if len(comp) == 1:
            idx = comp[0]
            results[idx] = (items[idx], clean_polys[idx], None, 0.0, [])
            continue

        # MOM structural precedence: compact elements (columns rho_iso >= 0.70) first, beams/slabs second
        def _sort_key(idx: int) -> tuple[Any, ...]:
            pg = clean_polys[idx]
            if precedence == "largest_first":
                return (-pg.area, items[idx].root_handle)
            if precedence == "smallest_first":
                return (pg.area, items[idx].root_handle)
            rho = isoperimetric_ribbon_ratio(pg) if pg.geom_type == "Polygon" else 0.0
            return (0 if rho >= 0.70 else 1, pg.area, items[idx].root_handle)

        ordered = sorted(comp, key=_sort_key)
        claimed: Any = None
        claimed_entries: list[tuple[Any, str]] = []
        for idx in ordered:
            pg = clean_polys[idx]
            if claimed is None:
                results[idx] = (items[idx], pg, None, 0.0, [])
                claimed = pg
                claimed_entries.append((pg, items[idx].root_handle))
                continue
            try:
                ded_geom = pg.intersection(claimed)
                ded_area = float(ded_geom.area) if (ded_geom is not None and not ded_geom.is_empty) else 0.0
                if ded_area > 1e-7:
                    net_geom = pg.difference(claimed)
                    peers = [
                        h for prev_g, h in claimed_entries
                        if prev_g.intersects(pg) and prev_g.intersection(pg).area > 1e-7
                    ][:4]
                    results[idx] = (items[idx], net_geom, ded_geom, ded_area, peers)
                else:
                    results[idx] = (items[idx], pg, None, 0.0, [])
                claimed = claimed.union(pg)
                claimed_entries.append((pg, items[idx].root_handle))
            except Exception:
                results[idx] = (items[idx], pg, None, 0.0, [])

    return [results[i] for i in range(n)]


def compute_paired_wall_centerlines_from_items(
    items: list[ExtractedGeomItem],
    min_thickness_raw: float,
    max_thickness_raw: float,
    *,
    collinear_tol: float = 1e-3,
    dedup_overlaps: bool = True,
) -> tuple[PairedWallResult, OverlapAnalysis, list[LineString]]:
    """Topology-preserving wall pairing that excludes compact columns & nested diffusers while pairing curved walls.

    Applies TRIZ Isoperimetric Ribbon Discriminant (rho_iso = 16*A/P^2 >= 0.85 => compact closed loop, not a wall),
    concentric compact nesting exclusion (MEP square diffusers), and smooth curved-arc concentric pairing.
    """
    if not items:
        empty_ov = OverlapAnalysis(0.0, 0.0, 0.0, [], [])
        return PairedWallResult(0.0, 0.0, 0.0, [], 0.0, []), empty_ov, []

    # Step 1: Identify compact closed loops (circular porch columns, square columns, MEP diffuser boxes)
    compact_polys: list[tuple[int, Polygon, float]] = []
    compact_ids: set[int] = set()
    for idx, it in enumerate(items):
        if it.geom is None or it.geom.is_empty:
            continue
        poly_cand: Polygon | None = None
        if isinstance(it.geom, Polygon):
            poly_cand = it.geom
        elif isinstance(it.geom, LineString) and len(it.geom.coords) >= 4:
            c0, c1 = it.geom.coords[0], it.geom.coords[-1]
            if math.hypot(c1[0] - c0[0], c1[1] - c0[1]) <= max(collinear_tol * 5.0, min_thickness_raw * 0.25):
                try:
                    p_try = Polygon(it.geom.coords)
                    if not p_try.is_valid:
                        p_try = p_try.buffer(0)
                    if isinstance(p_try, Polygon) and p_try.area > 1e-9:
                        poly_cand = p_try
                except Exception:
                    poly_cand = None
        if poly_cand is not None and poly_cand.area > 1e-9:
            rho = isoperimetric_ribbon_ratio(poly_cand)
            bx0, by0, bx1, by1 = poly_cand.bounds
            max_span = max(bx1 - bx0, by1 - by0)
            # Compact closed shape (circle rho=1.27, square rho=1.0, 1.5:1 column rho=0.96) sized like a column/fixture
            if rho >= 0.85 and max_span <= max_thickness_raw * 3.0:
                compact_ids.add(idx)
                compact_polys.append((idx, poly_cand, max_span))

    # Concentric compact nesting guard: also exclude slightly larger outer frames wrapping a compact inner loop
    # (e.g., nested square MEP diffusers where concentric nest depth >= 2 with isolated fixture gap ratio > 0.12)
    if len(compact_polys) >= 2:
        c_tree = STRtree([p for _, p, _ in compact_polys])
        for pos_a, (idx_a, pa, span_a) in enumerate(compact_polys):
            ca = pa.centroid
            for pos_b in c_tree.query(pa):
                pos_bi = int(pos_b)
                if pos_bi == pos_a:
                    continue
                idx_b, pb, span_b = compact_polys[pos_bi]
                if (
                    pb.area > pa.area * 1.05
                    and pb.contains(ca)
                    and pa.centroid.distance(pb.centroid) <= 0.15 * math.sqrt(pb.area)
                ):
                        t_gap = 0.5 * (span_b - span_a)
                        if t_gap / max(math.sqrt(pb.area), 1e-6) > 0.12:
                            compact_ids.add(idx_a)
                            compact_ids.add(idx_b)

    # Separate smooth curved multi-vertex open wall arcs from straight/linear wall candidates
    straight_items: list[ExtractedGeomItem] = []
    curved_chains: list[LineString] = []
    for idx, it in enumerate(items):
        if idx in compact_ids or it.geom is None or it.geom.is_empty:
            continue
        if isinstance(it.geom, LineString) and len(it.geom.coords) >= 5:
            coords = list(it.geom.coords)
            # Check if smooth curved arc (consecutive turning angles between 1 deg and 25 deg)
            turns: list[float] = []
            sharp = False
            for k in range(1, len(coords) - 1):
                v1x, v1y = coords[k][0] - coords[k - 1][0], coords[k][1] - coords[k - 1][1]
                v2x, v2y = coords[k + 1][0] - coords[k][0], coords[k + 1][1] - coords[k][1]
                l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
                if l1 > 1e-6 and l2 > 1e-6:
                    cos_a = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))
                    ang = math.degrees(math.acos(cos_a))
                    if ang > 28.0:
                        sharp = True
                        break
                    turns.append(ang)
            if not sharp and turns and sum(turns) >= 15.0:
                curved_chains.append(it.geom)
                continue
        straight_items.append(it)

    ov = analyze_and_deduplicate_lines(straight_items, collinear_tol=collinear_tol)
    base_segs = ov.merged_segments if dedup_overlaps else [
        LineString(it.geom.coords) for it in straight_items if isinstance(it.geom, LineString)
    ]
    # Bridge periodic collinear dashed double-line beams/walls (e.g. overhead roof beams drawn as dashed runs)
    # without bridging genuine door/window openings (gap capped strictly to <= 0.65 * max_thickness_raw)
    base_segs, bridged_dashes, bridged_gap_len = bridge_periodic_dashed_segments(
        base_segs,
        max_gap_raw=max_thickness_raw * 0.65,
        collinear_tol=collinear_tol,
    )
    pw_straight = compute_paired_wall_centerlines(
        base_segs,
        min_thickness_raw=min_thickness_raw,
        max_thickness_raw=max_thickness_raw,
    )

    # Step 2: Pair concentric curved wall chains via normal-distance & length-ratio coherence
    curved_paired_len = 0.0
    curved_unpaired_len = 0.0
    curved_thks: list[float] = []
    curved_paired_geoms: list[LineString] = []
    if curved_chains:
        used_c: set[int] = set()
        c_tree = STRtree(curved_chains)
        pad_r = max_thickness_raw * 1.15
        for i, ci in enumerate(curved_chains):
            len_i = ci.length
            if i in used_c or len_i <= min_thickness_raw:
                continue
            mid_i = ci.interpolate(0.5, normalized=True)
            b0, b1, b2, b3 = ci.bounds
            q_box = box(b0 - pad_r, b1 - pad_r, b2 + pad_r, b3 + pad_r)
            best_j = -1
            best_d = 1e18
            for cand_j in c_tree.query(q_box):
                j = int(cand_j)
                if j <= i or j in used_c:
                    continue
                cj = curved_chains[j]
                len_j = cj.length
                if len_j <= min_thickness_raw:
                    continue
                ratio_len = len_j / len_i
                if ratio_len < 0.50 or ratio_len > 2.0:
                    continue
                # Sample 5 points along ci and measure distance to cj (constant offset = concentric curved wall!)
                dists = [ci.interpolate(f, normalized=True).distance(cj) for f in (0.15, 0.32, 0.5, 0.68, 0.85)]
                med_d = sorted(dists)[2]
                if min_thickness_raw <= med_d <= max_thickness_raw:
                    spread = (max(dists) - min(dists)) / max(med_d, 1e-6)
                    if spread <= 0.18 and mid_i.distance(cj) <= max_thickness_raw * 1.1 and med_d < best_d:
                        best_d = med_d
                        best_j = j
            if best_j != -1:
                cj = curved_chains[best_j]
                used_c.add(i)
                used_c.add(best_j)
                # Analytically exact curved centerline length: 0.5 * (L_inner + L_outer) = R_mid * delta_phi
                curved_paired_len += 0.5 * (ci.length + cj.length)
                curved_thks.append(round(best_d, 3))
                curved_paired_geoms.extend([ci, cj])
        for i, ci in enumerate(curved_chains):
            if i not in used_c:
                curved_unpaired_len += ci.length

    total_paired = pw_straight.paired_segments_length + curved_paired_len
    total_unpaired = pw_straight.unpaired_segments_length + curved_unpaired_len
    total_raw_faces = sum(s.length for s in base_segs) + sum(c.length for c in curved_chains)
    paired_faces_sum = (pw_straight.paired_segments_length * 2.0) + (curved_paired_len * 2.0)
    combined_ratio = round(min(1.0, paired_faces_sum / max(total_raw_faces, 1e-9)), 4) if total_raw_faces > 1e-9 else 0.0
    combined_thks = sorted(set(pw_straight.detected_thicknesses + curved_thks))[:8]
    combined_paired_geoms = list(pw_straight.paired_geoms) + curved_paired_geoms

    combined_pw = PairedWallResult(
        centerline_length=total_paired + total_unpaired,
        paired_segments_length=total_paired,
        unpaired_segments_length=total_unpaired,
        detected_thicknesses=combined_thks,
        pair_ratio=combined_ratio,
        paired_geoms=combined_paired_geoms,
        bridged_dash_segments=bridged_dashes,
        bridged_gap_length=bridged_gap_len,
    )
    return combined_pw, ov, base_segs + curved_chains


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
