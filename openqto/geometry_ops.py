"""Deterministic 2D CAD geometry extraction, curve discretization, XCLIP, overlaps, gaps, and wall pairing."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

import ezdxf
from ezdxf import path as ezpath
from ezdxf.entities import DXFEntity, Ellipse, Insert
from ezdxf.math import Matrix44, NonUniformScalingError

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
    make_valid,
    unary_union,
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

_MAX_HATCH_LOOPS = 2000
_MAX_MINSERT_CELLS = 10000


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


def _extract_polygonal_geom(geom: BaseGeometry | None) -> BaseGeometry | None:
    """Extracts polygonal parts (Polygon / MultiPolygon) with positive area from any repaired geometry."""
    if geom is None or geom.is_empty:
        return None
    gt = getattr(geom, "geom_type", "")
    if gt == "Polygon":
        return geom if geom.area > 1e-11 else None
    if gt == "MultiPolygon":
        polys = [g for g in geom.geoms if getattr(g, "geom_type", "") == "Polygon" and g.area > 1e-11]
        if not polys:
            return None
        return polys[0] if len(polys) == 1 else MultiPolygon(polys)
    if gt == "GeometryCollection":
        polys_gc: list[Polygon] = []
        for sub in getattr(geom, "geoms", ()):
            extracted = _extract_polygonal_geom(sub)
            if extracted is None:
                continue
            if extracted.geom_type == "Polygon":
                polys_gc.append(extracted)
            elif extracted.geom_type == "MultiPolygon":
                polys_gc.extend(list(extracted.geoms))
        if not polys_gc:
            return None
        return polys_gc[0] if len(polys_gc) == 1 else MultiPolygon(polys_gc)
    return None


def _repair_polygon_valid(poly: BaseGeometry) -> tuple[BaseGeometry, bool]:
    """Repairs invalid/self-intersecting polygons without dropping lobes (conserves bowtie area)."""
    if poly is None or poly.is_empty:
        return poly, False
    if poly.is_valid:
        return poly, False
    try:
        fixed = make_valid(poly)
        extracted = _extract_polygonal_geom(fixed)
        if extracted is not None and not extracted.is_empty and extracted.area > 1e-11:
            return extracted, True
    except Exception:
        pass
    try:
        fb = poly.buffer(0)
        extracted_fb = _extract_polygonal_geom(fb)
        if extracted_fb is not None and not extracted_fb.is_empty and extracted_fb.area > 1e-11:
            return extracted_fb, True
    except Exception:
        pass
    return Polygon([]), True


def _iter_boundary_linestrings(geom: BaseGeometry | None) -> list[LineString]:
    """Extracts all boundary LineStrings from LineString, MultiLineString, Polygon, MultiPolygon, or GeometryCollection."""
    if geom is None or geom.is_empty:
        return []
    out: list[LineString] = []
    if isinstance(geom, LineString):
        out.append(geom)
    elif isinstance(geom, MultiLineString):
        out.extend(g for g in geom.geoms if not g.is_empty)
    elif isinstance(geom, Polygon):
        ext_coords = list(geom.exterior.coords)
        if len(ext_coords) >= 2:
            out.append(LineString(ext_coords))
        for interior in geom.interiors:
            i_coords = list(interior.coords)
            if len(i_coords) >= 2:
                out.append(LineString(i_coords))
    elif isinstance(geom, MultiPolygon) or hasattr(geom, "geoms"):
        for sub in geom.geoms:
            out.extend(_iter_boundary_linestrings(sub))
    return out


def _explode_linestrings_to_segments(lines: list[LineString]) -> list[LineString]:
    """Splits multi-vertex LineStrings into 2-point straight LineString segments."""
    segs: list[LineString] = []
    for ls in lines:
        coords = list(ls.coords)
        for i in range(len(coords) - 1):
            p0 = (float(coords[i][0]), float(coords[i][1]))
            p1 = (float(coords[i + 1][0]), float(coords[i + 1][1]))
            if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) > 1e-7:
                segs.append(LineString([p0, p1]))
    return segs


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
    metadata: dict[str, Any] = field(default_factory=dict)
    gross_outer_area_raw: float = 0.0
    hole_areas_raw: list[float] = field(default_factory=list)
    hole_geoms: list[BaseGeometry] = field(default_factory=list)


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

        poly: BaseGeometry = Polygon(world_pts)
        if not poly.is_valid:
            poly, _ = _repair_polygon_valid(poly)
        if isinstance(poly, Polygon) and poly.area > 1e-9:
            return poly
    except Exception:
        return None
    return None


def _path_safe_sagitta(p: ezpath.Path, base_sagitta: float) -> float:
    """Computes a tight, scale-safe sagitta using local curved-segment spans so long straight segments never coarsen fillets."""
    try:
        curve_spans: list[float] = []
        cur_pt = p.start
        for cmd in p.commands():
            ctype = cmd.type
            if ctype in (ezpath.Command.CURVE3_TO, ezpath.Command.CURVE4_TO):
                cpts = [cur_pt, *list(cmd)]
                xs = [float(v.x) for v in cpts]
                ys = [float(v.y) for v in cpts]
                cspan = max(max(xs) - min(xs), max(ys) - min(ys))
                if cspan > 1e-9:
                    curve_spans.append(cspan)
            if len(cmd) > 0:
                cur_pt = cmd[0]
        if curve_spans:
            min_cs = min(curve_spans)
            max_cs = max(curve_spans)
            eff_span = max(min_cs, max_cs * 1e-3)
            # 1.25e-4 * local curve span yields ~0.01% arc-length error and ~0.03% area error without vertex blowup
            rel_sag = eff_span * 1.25e-4
            return max(min(base_sagitta, rel_sag) if base_sagitta > rel_sag * 4.0 else rel_sag, eff_span * 1e-4, 1e-5)
        pts = list(p.control_vertices())
        if len(pts) >= 2:
            xs = [float(v.x) for v in pts]
            ys = [float(v.y) for v in pts]
            span = max(max(xs) - min(xs), max(ys) - min(ys))
            return max(min(base_sagitta, span * 2.5e-4), span * 1.25e-4, 1e-5)
    except Exception:
        pass
    return max(base_sagitta, 1e-4)


def _flatten_path_bounded(p: ezpath.Path, sagitta: float, max_vertices: int = 2048) -> list[tuple[float, float]]:
    """Flattens an ezpath.Path with bounded vertex budget while preserving tight sagitta on curves."""
    sag = max(sagitta, 1e-6)
    for _ in range(4):
        pts = [(float(v.x), float(v.y)) for v in p.flattening(distance=sag)]
        if len(pts) <= max_vertices:
            return pts
        sag *= 2.5
    return [(float(v.x), float(v.y)) for v in p.flattening(distance=sag)]


def _analytical_polyline_length_2d(entity: DXFEntity, *, is_closed: bool) -> float | None:
    """Computes exact analytical 2D length (straight chords + circular bulge arcs) for LWPOLYLINE / 2D POLYLINE."""
    try:
        dxftype = entity.dxftype()
        raw_pts: list[tuple[float, float, float]] = []
        if dxftype == "LWPOLYLINE":
            for x, y, b in entity.get_points("xyb"):
                fx, fy, fb = float(x), float(y), float(b)
                if math.isfinite(fx) and math.isfinite(fy) and math.isfinite(fb):
                    raw_pts.append((fx, fy, fb))
        elif dxftype == "POLYLINE" and not getattr(entity, "is_3d_polyline", False):
            for v in entity.vertices:
                loc = v.dxf.location
                fx, fy = float(loc.x), float(loc.y)
                fb = float(v.dxf.get("bulge", 0.0) or 0.0)
                if math.isfinite(fx) and math.isfinite(fy) and math.isfinite(fb):
                    raw_pts.append((fx, fy, fb))
        else:
            return None
        n = len(raw_pts)
        if n < 2:
            return None
        seg_count = n if is_closed else (n - 1)
        total = 0.0
        for i in range(seg_count):
            x0, y0, b = raw_pts[i]
            x1, y1, _ = raw_pts[(i + 1) % n]
            chord = math.hypot(x1 - x0, y1 - y0)
            if chord <= 1e-12:
                continue
            ab = abs(b)
            if ab <= 1e-12:
                total += chord
            else:
                half_theta = 2.0 * math.atan(ab)
                sin_ht = math.sin(half_theta)
                if abs(sin_ht) > 1e-12:
                    total += chord * half_theta / sin_ht
                else:
                    total += chord
        return total if total > 1e-9 else None
    except Exception:
        return None


def _entity_is_closed_polyline(entity: DXFEntity) -> bool:
    """Safely detects closure on both LWPOLYLINE (.closed) and heavy 2D/3D POLYLINE (.is_closed)."""
    if hasattr(entity, "closed"):
        return bool(entity.closed)
    return bool(getattr(entity, "is_closed", False))


def _polyline_has_bulge(entity: DXFEntity) -> bool:
    """Returns True if an LWPOLYLINE or 2D POLYLINE contains any non-zero bulge arc segment."""
    try:
        dt = entity.dxftype()
        if dt == "LWPOLYLINE":
            return any(abs(float(b)) > 1e-9 for _, _, b in entity.get_points("xyb"))
        if dt == "POLYLINE" and not getattr(entity, "is_3d_polyline", False):
            return any(abs(float(v.dxf.get("bulge", 0.0) or 0.0)) > 1e-9 for v in entity.vertices)
    except Exception:
        pass
    return False


def _path_to_poly_item(
    p: ezpath.Path,
    *,
    is_flag_closed: bool,
    max_sagitta_raw: float,
    handle: str,
    root_handle: str,
    layer: str,
    dxftype: str,
    analytic_len: float | None = None,
) -> ExtractedGeomItem | None:
    """Converts a flattened ezpath.Path into a closed_poly / open_poly / curve_or_line ExtractedGeomItem."""
    sag = _path_safe_sagitta(p, max_sagitta_raw)
    pts = _flatten_path_bounded(p, sag)
    clean_pts: list[tuple[float, float]] = []
    for pt in pts:
        if not (math.isfinite(pt[0]) and math.isfinite(pt[1])):
            continue
        if not clean_pts or math.hypot(pt[0] - clean_pts[-1][0], pt[1] - clean_pts[-1][1]) > 1e-8:
            clean_pts.append(pt)
    if len(clean_pts) < 2:
        return None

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
            poly: BaseGeometry = Polygon(ring)
            was_self_int = False
            if not poly.is_valid:
                poly, was_self_int = _repair_polygon_valid(poly)
            if not poly.is_empty and poly.area > 1e-9:
                meta: dict[str, Any] = {"self_intersecting": True} if was_self_int else {}
                return ExtractedGeomItem(
                    handle=handle,
                    root_handle=root_handle,
                    layer=layer,
                    dxftype=dxftype,
                    geom_kind="closed_poly",
                    geom=poly,
                    raw_length=analytic_len if (analytic_len is not None and analytic_len > 0) else ls.length,
                    raw_area=poly.area,
                    is_closed=True,
                    open_gap_raw=0.0,
                    metadata=meta,
                )

    ls = LineString(clean_pts)
    gap = start_end_dist if len(clean_pts) >= 3 else 0.0
    return ExtractedGeomItem(
        handle=handle,
        root_handle=root_handle,
        layer=layer,
        dxftype=dxftype,
        geom_kind="open_poly" if len(clean_pts) >= 3 else "curve_or_line",
        geom=ls,
        raw_length=analytic_len if (analytic_len is not None and analytic_len > 0) else ls.length,
        raw_area=0.0,
        is_closed=False,
        open_gap_raw=gap,
    )


def entity_to_geometry(
    entity: DXFEntity,
    max_sagitta_raw: float = 0.001,
    inherited_layer: str | None = None,
    root_handle: str | None = None,
) -> ExtractedGeomItem | None:
    """Converts a primitive DXF entity into exact 2D/3D-length geometry with bounded sagitta curve accuracy."""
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
        sx, sy, sz = float(s.x), float(s.y), float(getattr(s, "z", 0.0))
        ex, ey, ez = float(e.x), float(e.y), float(getattr(e, "z", 0.0))
        if not all(math.isfinite(v) for v in (sx, sy, sz, ex, ey, ez)):
            return None
        dx, dy, dz = ex - sx, ey - sy, ez - sz
        dist_2d = math.hypot(dx, dy)
        dist_3d = math.hypot(dx, dy, dz)
        if dist_3d <= 1e-9:
            return None
        meta_line: dict[str, Any] = {}
        if abs(dz) > 1e-6:
            meta_line = {
                "z0": sz,
                "z1": ez,
                "dz": dz,
                "length_2d_raw": dist_2d,
                "length_3d_raw": dist_3d,
            }
        if dist_2d <= 1e-9:
            meta_line["is_vertical_3d"] = True
            return ExtractedGeomItem(
                handle=handle,
                root_handle=r_handle,
                layer=layer,
                dxftype=dxftype,
                geom_kind="curve_or_line",
                geom=Point(sx, sy),
                raw_length=dist_3d,
                metadata=meta_line,
            )
        ls = LineString([(sx, sy), (ex, ey)])
        return ExtractedGeomItem(
            handle=handle,
            root_handle=r_handle,
            layer=layer,
            dxftype=dxftype,
            geom_kind="curve_or_line",
            geom=ls,
            raw_length=dist_3d if abs(dz) > 1e-6 else dist_2d,
            metadata=meta_line,
        )

    if dxftype in ("SOLID", "TRACE", "3DFACE"):
        try:
            wcs_pts = list(entity.wcs_vertices())
            pts_2d: list[tuple[float, float]] = []
            zs: list[float] = []
            for v in wcs_pts:
                vx, vy, vz = float(v.x), float(v.y), float(getattr(v, "z", 0.0))
                if not (math.isfinite(vx) and math.isfinite(vy) and math.isfinite(vz)):
                    continue
                if not pts_2d or math.hypot(vx - pts_2d[-1][0], vy - pts_2d[-1][1]) > 1e-8:
                    pts_2d.append((vx, vy))
                    zs.append(vz)
            if len(pts_2d) >= 2 and math.hypot(pts_2d[-1][0] - pts_2d[0][0], pts_2d[-1][1] - pts_2d[0][1]) <= 1e-8:
                pts_2d.pop()
                zs.pop()
            if len(pts_2d) < 3:
                return None
            poly_s: BaseGeometry = Polygon(pts_2d)
            was_si = False
            if not poly_s.is_valid:
                poly_s, was_si = _repair_polygon_valid(poly_s)
            if poly_s.is_empty or poly_s.area <= 1e-9:
                return None
            meta_s: dict[str, Any] = {"self_intersecting": True} if was_si else {}
            return ExtractedGeomItem(
                handle=handle,
                root_handle=r_handle,
                layer=layer,
                dxftype=dxftype,
                geom_kind="closed_poly",
                geom=poly_s,
                raw_length=poly_s.length,
                raw_area=poly_s.area,
                is_closed=True,
                metadata=meta_s,
            )
        except Exception:
            return None

    if dxftype == "CIRCLE":
        r = abs(float(entity.dxf.radius))
        if r <= 1e-9 or not math.isfinite(r):
            return None
        p = ezpath.make_path(entity)
        sag = max(min(max_sagitta_raw, r * 5e-4), r * 2.5e-4, 1e-5)
        pts = _flatten_path_bounded(p, sag, max_vertices=512)
        if len(pts) < 4:
            return None
        poly_c: BaseGeometry = Polygon(pts)
        if not poly_c.is_valid:
            poly_c, _ = _repair_polygon_valid(poly_c)
        return ExtractedGeomItem(
            handle=handle,
            root_handle=r_handle,
            layer=layer,
            dxftype=dxftype,
            geom_kind="closed_poly",
            geom=poly_c,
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
                sag = max(min(max_sagitta_raw, r * 5e-4), r * 2.5e-4, 1e-5)
            pts = _flatten_path_bounded(p, sag, max_vertices=512 if dxftype in ("ARC", "ELLIPSE") else 2048)
            if len(pts) < 2:
                return None
            gap = math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1])
            is_closed_flag = bool(getattr(entity, "closed", False)) or (
                dxftype == "ELLIPSE"
                and abs(abs(entity.dxf.end_param - entity.dxf.start_param) - 2.0 * math.pi) < 1e-4
            )
            ls = LineString(pts)
            analytic_len = ls.length
            analytic_area: float | None = None
            if dxftype == "ARC":
                r = abs(float(entity.dxf.radius))
                a0 = math.radians(float(entity.dxf.start_angle))
                a1 = math.radians(float(entity.dxf.end_angle))
                sweep = (a1 - a0) % (2.0 * math.pi)
                if sweep == 0.0:
                    sweep = 2.0 * math.pi
                analytic_len = r * sweep
            elif dxftype == "ELLIPSE" and is_closed_flag:
                maj = entity.dxf.major_axis
                a_semi = math.hypot(float(maj.x), float(maj.y))
                b_semi = a_semi * abs(float(entity.dxf.ratio))
                if a_semi > 1e-9 and b_semi > 1e-9 and math.isfinite(a_semi) and math.isfinite(b_semi):
                    analytic_area = math.pi * a_semi * b_semi
                    h_ram = ((a_semi - b_semi) / (a_semi + b_semi)) ** 2
                    analytic_len = math.pi * (a_semi + b_semi) * (
                        1.0 + (3.0 * h_ram) / (10.0 + math.sqrt(max(0.0, 4.0 - 3.0 * h_ram)))
                    )

            if (is_closed_flag or gap <= 1e-6) and len(pts) >= 4:
                poly_e: BaseGeometry = Polygon(pts)
                was_si_e = False
                if not poly_e.is_valid:
                    poly_e, was_si_e = _repair_polygon_valid(poly_e)
                if not poly_e.is_empty and poly_e.area > 1e-9:
                    meta_e: dict[str, Any] = {"self_intersecting": True} if was_si_e else {}
                    return ExtractedGeomItem(
                        handle=handle,
                        root_handle=r_handle,
                        layer=layer,
                        dxftype=dxftype,
                        geom_kind="closed_poly",
                        geom=poly_e,
                        raw_length=analytic_len,
                        raw_area=analytic_area if analytic_area is not None else poly_e.area,
                        is_closed=True,
                        metadata=meta_e,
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
        if dxftype == "POLYLINE" and (
            getattr(entity, "is_polygon_mesh", False) or getattr(entity, "is_poly_face_mesh", False)
        ):
            return None
        try:
            is_flag_closed = _entity_is_closed_polyline(entity)
            if dxftype == "POLYLINE" and getattr(entity, "is_3d_polyline", False):
                v3: list[tuple[float, float, float]] = []
                for v in entity.vertices:
                    loc = v.dxf.location
                    vx, vy, vz = float(loc.x), float(loc.y), float(getattr(loc, "z", 0.0))
                    if not (math.isfinite(vx) and math.isfinite(vy) and math.isfinite(vz)):
                        continue
                    if not v3 or math.hypot(vx - v3[-1][0], vy - v3[-1][1], vz - v3[-1][2]) > 1e-8:
                        v3.append((vx, vy, vz))
                if len(v3) < 2:
                    return None
                len_3d = sum(
                    math.hypot(v3[i + 1][0] - v3[i][0], v3[i + 1][1] - v3[i][1], v3[i + 1][2] - v3[i][2])
                    for i in range(len(v3) - 1)
                )
                if is_flag_closed and len(v3) >= 3:
                    close_3d = math.hypot(v3[0][0] - v3[-1][0], v3[0][1] - v3[-1][1], v3[0][2] - v3[-1][2])
                    if close_3d > 1e-8:
                        len_3d += close_3d
                has_z = any(abs(p[2] - v3[0][2]) > 1e-6 for p in v3)
                pts_2d_3: list[tuple[float, float]] = []
                for vx, vy, _vz in v3:
                    if not pts_2d_3 or math.hypot(vx - pts_2d_3[-1][0], vy - pts_2d_3[-1][1]) > 1e-8:
                        pts_2d_3.append((vx, vy))
                meta_3d: dict[str, Any] = (
                    {"is_3d_polyline": True, "length_3d_raw": len_3d, "z0": v3[0][2], "z1": v3[-1][2]}
                    if has_z
                    else {}
                )
                if len(pts_2d_3) < 2:
                    if len_3d > 1e-6:
                        meta_3d["is_vertical_3d"] = True
                        return ExtractedGeomItem(
                            handle=handle,
                            root_handle=r_handle,
                            layer=layer,
                            dxftype=dxftype,
                            geom_kind="curve_or_line",
                            geom=Point(v3[0][0], v3[0][1]),
                            raw_length=len_3d,
                            metadata=meta_3d,
                        )
                    return None
                start_end_2d = math.hypot(pts_2d_3[-1][0] - pts_2d_3[0][0], pts_2d_3[-1][1] - pts_2d_3[0][1])
                geom_closed_3 = is_flag_closed or (len(pts_2d_3) >= 4 and start_end_2d <= 1e-6)
                if geom_closed_3:
                    ring3 = list(pts_2d_3)
                    if math.hypot(ring3[-1][0] - ring3[0][0], ring3[-1][1] - ring3[0][1]) > 1e-8:
                        ring3.append(ring3[0])
                    if len(ring3) >= 4:
                        ls3 = LineString(ring3)
                        poly3: BaseGeometry = Polygon(ring3)
                        was_si3 = False
                        if not poly3.is_valid:
                            poly3, was_si3 = _repair_polygon_valid(poly3)
                        if not poly3.is_empty and poly3.area > 1e-9:
                            if was_si3:
                                meta_3d["self_intersecting"] = True
                            return ExtractedGeomItem(
                                handle=handle,
                                root_handle=r_handle,
                                layer=layer,
                                dxftype=dxftype,
                                geom_kind="closed_poly",
                                geom=poly3,
                                raw_length=len_3d if has_z else ls3.length,
                                raw_area=poly3.area,
                                is_closed=True,
                                open_gap_raw=0.0,
                                metadata=meta_3d,
                            )
                ls3_open = LineString(pts_2d_3)
                return ExtractedGeomItem(
                    handle=handle,
                    root_handle=r_handle,
                    layer=layer,
                    dxftype=dxftype,
                    geom_kind="open_poly" if len(pts_2d_3) >= 3 else "curve_or_line",
                    geom=ls3_open,
                    raw_length=len_3d if has_z else ls3_open.length,
                    raw_area=0.0,
                    is_closed=False,
                    open_gap_raw=start_end_2d if len(pts_2d_3) >= 3 else 0.0,
                    metadata=meta_3d,
                )

            p = ezpath.make_path(entity)
            analytic_len_2d = _analytical_polyline_length_2d(entity, is_closed=is_flag_closed)
            return _path_to_poly_item(
                p,
                is_flag_closed=is_flag_closed,
                max_sagitta_raw=max_sagitta_raw,
                handle=handle,
                root_handle=r_handle,
                layer=layer,
                dxftype=dxftype,
                analytic_len=analytic_len_2d,
            )
        except Exception:
            return None

    if dxftype == "HATCH":
        try:
            paths = list(ezpath.from_hatch(entity))
            if not paths:
                return None
            truncated = len(paths) > _MAX_HATCH_LOOPS
            rings: list[Polygon] = []
            for hp in paths[:_MAX_HATCH_LOOPS]:
                sag = _path_safe_sagitta(hp, max_sagitta_raw)
                pts = _flatten_path_bounded(hp, sag)
                if len(pts) >= 3:
                    poly_h: BaseGeometry = Polygon(pts)
                    if not poly_h.is_valid:
                        poly_h, _ = _repair_polygon_valid(poly_h)
                    if not poly_h.is_empty and poly_h.area > 1e-9:
                        if isinstance(poly_h, Polygon):
                            rings.append(poly_h)
                        elif isinstance(poly_h, MultiPolygon):
                            rings.extend(list(poly_h.geoms))
            if not rings:
                return None
            rings.sort(key=lambda g: g.area, reverse=True)
            # Containment-parity classification (even = outer shells/islands, odd = interior holes)
            depths: list[int] = [0] * len(rings)
            r_bounds = [r.bounds for r in rings]
            for i in range(len(rings)):
                pt = rings[i].representative_point()
                bi = r_bounds[i]
                d = 0
                for j in range(i):
                    bj = r_bounds[j]
                    if (
                        rings[j].area > rings[i].area * 1.001
                        and bj[0] <= bi[0] + 1e-6
                        and bj[1] <= bi[1] + 1e-6
                        and bj[2] >= bi[2] - 1e-6
                        and bj[3] >= bi[3] - 1e-6
                        and rings[j].contains(pt)
                    ):
                        d += 1
                depths[i] = d

            even_shells = [rings[i] for i in range(len(rings)) if depths[i] % 2 == 0]
            odd_holes = [rings[i] for i in range(len(rings)) if depths[i] % 2 == 1]

            assembled = assemble_compound_polygon(rings, even_odd=False)
            if not assembled:
                return None
            acc: BaseGeometry = assembled[0] if len(assembled) == 1 else MultiPolygon(assembled)
            if acc.is_empty or acc.area <= 1e-9:
                return None

            gross_outer = float(even_shells[0].area) if len(even_shells) == 1 else float(unary_union(even_shells).area)
            hole_areas = [float(h.area) for h in odd_holes]
            meta_h: dict[str, Any] = {
                "gross_outer_area_raw": gross_outer,
                "hole_count": len(odd_holes),
                "hole_areas_raw": hole_areas,
            }
            if truncated:
                meta_h["hatch_loops_truncated"] = True
                meta_h["hatch_total_paths"] = len(paths)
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
                metadata=meta_h,
                gross_outer_area_raw=gross_outer,
                hole_areas_raw=hole_areas,
                hole_geoms=list(odd_holes),
            )
        except Exception:
            return None

    return None


def _build_insert_block_ref(
    doc: ezdxf.document.Drawing,
    insert: Insert,
    *,
    handle: str,
    root_handle: str,
    eff_layer: str,
    eff_name: str,
    attrs: dict[str, str],
    was_xclipped: bool,
    metadata: dict[str, Any] | None = None,
) -> ExtractedGeomItem:
    sx = float(insert.dxf.get("xscale", 1.0))
    sy = float(insert.dxf.get("yscale", 1.0))
    sz = float(insert.dxf.get("zscale", 1.0))
    ins_pt = insert.dxf.insert
    return ExtractedGeomItem(
        handle=handle,
        root_handle=root_handle,
        layer=eff_layer,
        dxftype="INSERT",
        geom_kind="block_ref",
        geom=Point(float(ins_pt.x), float(ins_pt.y)),
        block_name=safe_cad_identifier(insert.dxf.get("name", "")),
        effective_block_name=eff_name,
        block_scale=(sx, sy, sz),
        was_xclipped=was_xclipped,
        attributes=dict(attrs),
        metadata=dict(metadata) if metadata else {},
    )


def expand_minsert_block_refs(
    doc: ezdxf.document.Drawing,
    insert: Insert,
    *,
    inherited_layer: str | None = None,
    root_handle: str | None = None,
    active_clip: Polygon | None = None,
) -> list[ExtractedGeomItem]:
    """Expands an INSERT or MINSERT grid array into all individual block_ref items (1 for normal, R*C for MINSERT)."""
    extra_refs: list[ExtractedGeomItem] = []
    _, primary_ref = expand_insert_recursive(
        doc=doc,
        insert=insert,
        max_depth=0,
        inherited_layer=inherited_layer,
        root_handle=root_handle,
        active_clip=active_clip,
        nested_block_refs=extra_refs,
    )
    out = [primary_ref]
    out.extend(extra_refs)
    return out


def _apply_clip_to_item(item: ExtractedGeomItem, combined_clip: Polygon | None) -> ExtractedGeomItem | None:
    if combined_clip is None or item.geom is None:
        return item
    clipped = item.geom.intersection(combined_clip)
    if clipped.is_empty:
        return None
    item.geom = clipped
    item.was_xclipped = True
    if item.geom_kind in ("closed_poly", "hatch"):
        item.raw_area = clipped.area
        item.raw_length = clipped.length
    else:
        item.raw_length = clipped.length
    return item


def expand_insert_recursive(
    doc: ezdxf.document.Drawing,
    insert: Insert,
    max_sagitta_raw: float = 0.001,
    depth: int = 0,
    max_depth: int = 4,
    inherited_layer: str | None = None,
    root_handle: str | None = None,
    active_clip: Polygon | None = None,
    nested_block_refs: list[ExtractedGeomItem] | None = None,
) -> tuple[list[ExtractedGeomItem], ExtractedGeomItem]:
    """Expands nested, MINSERT array, and non-uniformly scaled INSERT blocks while applying exact XCLIP clipping."""
    handle = safe_cad_identifier(insert.dxf.get("handle", "")) or "VIRTUAL_INS"
    r_handle = root_handle or handle
    raw_layer = safe_cad_identifier(insert.dxf.get("layer", "0"))
    eff_layer = inherited_layer if (raw_layer == "0" and inherited_layer) else raw_layer

    eff_name = resolve_effective_block_name(doc, insert)
    sx = float(insert.dxf.get("xscale", 1.0))
    sy = float(insert.dxf.get("yscale", 1.0))
    rows = max(1, int(insert.dxf.get("row_count", 1) or 1))
    cols = max(1, int(insert.dxf.get("column_count", 1) or 1))
    mcount = rows * cols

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

    ref_meta: dict[str, Any] = {}
    if mcount > 1:
        ref_meta = {"minsert_rows": rows, "minsert_cols": cols, "minsert_count": mcount, "minsert_index": 0}

    block_ref_item = _build_insert_block_ref(
        doc,
        insert,
        handle=handle,
        root_handle=r_handle,
        eff_layer=eff_layer,
        eff_name=eff_name,
        attrs=attrs,
        was_xclipped=combined_clip is not None,
        metadata=ref_meta,
    )

    cell_inserts: list[Insert] = [insert]
    if mcount > 1:
        try:
            cell_inserts = list(insert.multi_insert())[:_MAX_MINSERT_CELLS]
        except Exception:
            cell_inserts = [insert]
        if nested_block_refs is not None:
            for c_idx, cell_ins in enumerate(cell_inserts[1:], start=1):
                c_bref = _build_insert_block_ref(
                    doc,
                    cell_ins,
                    handle=f"{handle}_M{c_idx}",
                    root_handle=r_handle,
                    eff_layer=eff_layer,
                    eff_name=eff_name,
                    attrs=attrs,
                    was_xclipped=combined_clip is not None,
                    metadata={
                        "minsert_rows": rows,
                        "minsert_cols": cols,
                        "minsert_count": mcount,
                        "minsert_index": c_idx,
                    },
                )
                if combined_clip is None or (c_bref.geom is not None and combined_clip.intersects(c_bref.geom)):
                    nested_block_refs.append(c_bref)

    if depth >= max_depth:
        return [], block_ref_item

    children: list[ExtractedGeomItem] = []

    def _expand_single_insert(cell_ins: Insert) -> None:
        c_sx = float(cell_ins.dxf.get("xscale", sx))
        c_sy = float(cell_ins.dxf.get("yscale", sy))
        is_non_uniform = abs(abs(c_sx) - abs(c_sy)) > 1e-6

        blk = None
        has_bulged_poly = False
        if is_non_uniform:
            try:
                blk = cell_ins.block()
                if blk is not None:
                    has_bulged_poly = any(
                        e.dxftype() in ("LWPOLYLINE", "POLYLINE") and _polyline_has_bulge(e) for e in blk
                    )
            except Exception:
                blk = None
                has_bulged_poly = False

        if is_non_uniform and blk is not None and has_bulged_poly:
            # Preserve closed/open bulged polylines directly through affine path transform instead of letting
            # virtual_entities() shatter them into disconnected open ELLIPSE + LINE fragments.
            m = cell_ins.matrix44()
            for src_ent in blk:
                stype = src_ent.dxftype()
                if stype == "ATTDEF":
                    continue
                if stype in ("LWPOLYLINE", "POLYLINE"):
                    if stype == "POLYLINE" and (
                        getattr(src_ent, "is_polygon_mesh", False) or getattr(src_ent, "is_poly_face_mesh", False)
                    ):
                        continue
                    try:
                        raw_l = safe_cad_identifier(src_ent.dxf.get("layer", "0"))
                        ent_layer = eff_layer if raw_l == "0" else raw_l
                        ent_handle = safe_cad_identifier(src_ent.dxf.get("handle", "")) or r_handle
                        p_world = ezpath.make_path(src_ent).transform(m)
                        item = _path_to_poly_item(
                            p_world,
                            is_flag_closed=_entity_is_closed_polyline(src_ent),
                            max_sagitta_raw=max_sagitta_raw,
                            handle=ent_handle,
                            root_handle=r_handle,
                            layer=ent_layer,
                            dxftype=stype,
                        )
                        if item is not None:
                            clipped_item = _apply_clip_to_item(item, combined_clip)
                            if clipped_item is not None:
                                children.append(clipped_item)
                    except Exception:
                        continue
                else:
                    try:
                        ecopy = src_ent.copy()
                        if hasattr(ecopy, "remove_association"):
                            ecopy.remove_association()
                        try:
                            ecopy.transform(m)
                        except NonUniformScalingError:
                            if stype in ("ARC", "CIRCLE") and abs(float(ecopy.dxf.radius)) > 1e-9:
                                ecopy = Ellipse.from_arc(ecopy).transform(m)
                            else:
                                continue
                        if ecopy.dxftype() == "INSERT":
                            sub_children, sub_ref = expand_insert_recursive(
                                doc=doc,
                                insert=ecopy,
                                max_sagitta_raw=max_sagitta_raw,
                                depth=depth + 1,
                                max_depth=max_depth,
                                inherited_layer=eff_layer,
                                root_handle=r_handle,
                                active_clip=combined_clip,
                                nested_block_refs=nested_block_refs,
                            )
                            if combined_clip is None or (sub_ref.geom and combined_clip.intersects(sub_ref.geom)):
                                children.append(sub_ref)
                                if nested_block_refs is not None:
                                    nested_block_refs.append(sub_ref)
                            children.extend(sub_children)
                        else:
                            item_e = entity_to_geometry(
                                ecopy,
                                max_sagitta_raw=max_sagitta_raw,
                                inherited_layer=eff_layer,
                                root_handle=r_handle,
                            )
                            if item_e is not None:
                                clipped_e = _apply_clip_to_item(item_e, combined_clip)
                                if clipped_e is not None:
                                    children.append(clipped_e)
                    except Exception:
                        continue
            return

        for ve in cell_ins.virtual_entities():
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
                    nested_block_refs=nested_block_refs,
                )
                if combined_clip is None or (sub_ref.geom and combined_clip.intersects(sub_ref.geom)):
                    children.append(sub_ref)
                    if nested_block_refs is not None:
                        nested_block_refs.append(sub_ref)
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
                clipped_item = _apply_clip_to_item(item, combined_clip)
                if clipped_item is not None:
                    children.append(clipped_item)

    try:
        for cell_ins in cell_inserts:
            _expand_single_insert(cell_ins)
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


def _local_origin_from_segments(
    segments: list[tuple[tuple[float, float], tuple[float, float]]],
) -> tuple[float, float]:
    """Computes local bounding-box center (ox, oy) to eliminate float64 Hough cancellation at UTM coordinates."""
    if not segments:
        return (0.0, 0.0)
    min_x = min(min(p1[0], p2[0]) for p1, p2 in segments)
    max_x = max(max(p1[0], p2[0]) for p1, p2 in segments)
    min_y = min(min(p1[1], p2[1]) for p1, p2 in segments)
    max_y = max(max(p1[1], p2[1]) for p1, p2 in segments)
    return (0.5 * (min_x + max_x), 0.5 * (min_y + max_y))


def analyze_and_deduplicate_lines(
    items: list[ExtractedGeomItem],
    collinear_tol: float = 1e-3,
) -> OverlapAnalysis:
    """Detects exact and partial collinear overlapping segments using UTM-safe local origin and bin-free clustering."""
    segments: list[tuple[tuple[float, float], tuple[float, float], str]] = []
    raw_total = 0.0

    for it in items:
        if it.geom is None:
            continue
        for ls in _iter_boundary_linestrings(it.geom):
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

    ox, oy = _local_origin_from_segments([(p1, p2) for p1, p2, _ in segments])
    angle_tol = 1e-3
    rho_tol = max(collinear_tol, 1e-6)

    # Precompute local coordinates and direction angles in [0, pi)
    # Entry: (theta, q1, q2, handle)
    indexed: list[tuple[float, tuple[float, float], tuple[float, float], str]] = []
    for p1, p2, h in segments:
        q1 = (p1[0] - ox, p1[1] - oy)
        q2 = (p2[0] - ox, p2[1] - oy)
        dx = q2[0] - q1[0]
        dy = q2[1] - q1[1]
        theta = math.atan2(dy, dx) % math.pi
        if abs(theta - math.pi) < angle_tol * 0.5:
            theta = 0.0
        indexed.append((theta, q1, q2, h))

    # Sorted-sweep angle clustering (prevents angle bin-boundary straddling & handles 0/pi wraparound)
    indexed.sort(key=lambda x: x[0])
    ang_clusters: list[list[tuple[float, tuple[float, float], tuple[float, float], str]]] = [[indexed[0]]]
    for ent in indexed[1:]:
        if ent[0] - ang_clusters[-1][-1][0] <= angle_tol and ent[0] - ang_clusters[-1][0][0] <= angle_tol * 2.5:
            ang_clusters[-1].append(ent)
        else:
            ang_clusters.append([ent])
    if (
        len(ang_clusters) >= 2
        and (math.pi - ang_clusters[-1][-1][0]) + ang_clusters[0][0][0] <= angle_tol
        and (math.pi - ang_clusters[-1][0][0]) + ang_clusters[0][-1][0] <= angle_tol * 2.5
    ):
        ang_clusters[0].extend(ang_clusters.pop())

    dedup_total = 0.0
    overlap_handles: set[str] = set()
    merged_lines: list[LineString] = []

    for a_grp in ang_clusters:
        # Canonical direction for this angle cluster (circular mean doubled angle avoids 0/pi cancellation)
        cx_a = sum(math.cos(2.0 * e[0]) for e in a_grp)
        cy_a = sum(math.sin(2.0 * e[0]) for e in a_grp)
        theta_c = (0.5 * math.atan2(cy_a, cx_a)) % math.pi
        ux, uy = math.cos(theta_c), math.sin(theta_c)

        # Compute local midpoint rho and [tmin, tmax] projections relative to (ox, oy)
        # Entry: (rho_mid, tmin, tmax, h, q1, q2)
        proj: list[tuple[float, float, float, str, tuple[float, float], tuple[float, float]]] = []
        for _th, q1, q2, h in a_grp:
            mx = 0.5 * (q1[0] + q2[0])
            my = 0.5 * (q1[1] + q2[1])
            rho_m = -mx * uy + my * ux
            t1 = q1[0] * ux + q1[1] * uy
            t2 = q2[0] * ux + q2[1] * uy
            tmin, tmax = (t1, t2) if t1 <= t2 else (t2, t1)
            proj.append((rho_m, tmin, tmax, h, q1, q2))

        # Sorted-sweep rho clustering (eliminates hard round(rho/tol) bin-boundary misses)
        proj.sort(key=lambda x: x[0])
        rho_groups: list[list[tuple[float, float, float, str, tuple[float, float], tuple[float, float]]]] = []
        for item in proj:
            rho_m, _tmin, _tmax, _h, q1, q2 = item
            placed = False
            # Check trailing open rho groups whose anchor rho is within 2*rho_tol
            for rg in reversed(rho_groups):
                anchor_rho = rg[0][0]
                if rho_m - anchor_rho > rho_tol * 2.0:
                    break
                # Verify both endpoints lie within local collinear tolerance of anchor line
                aq1, aq2 = rg[0][4], rg[0][5]
                adx, ady = aq2[0] - aq1[0], aq2[1] - aq1[1]
                alen = math.hypot(adx, ady)
                if alen > 1e-9:
                    d1 = abs((q1[0] - aq1[0]) * (-ady) + (q1[1] - aq1[1]) * adx) / alen
                    d2 = abs((q2[0] - aq1[0]) * (-ady) + (q2[1] - aq1[1]) * adx) / alen
                    if max(d1, d2) <= max(rho_tol * 1.5, 1e-5) and abs(rho_m - anchor_rho) <= rho_tol * 1.5:
                        rg.append(item)
                        placed = True
                        break
            if not placed:
                rho_groups.append([item])

        for r_grp in rho_groups:
            r_grp.sort(key=lambda x: (x[1], -x[2]))
            rho_avg = sum(x[0] for x in r_grp) / len(r_grp)
            bx = ox - rho_avg * uy
            by = oy + rho_avg * ux

            cur_s, cur_e, cur_h = r_grp[0][1], r_grp[0][2], r_grp[0][3]
            for nxt in r_grp[1:]:
                ns, ne, nh = nxt[1], nxt[2], nxt[3]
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
    pair_widths_raw: list[tuple[float, float]] = field(default_factory=list)
    consumed_faces_length: float = 0.0
    centerline_geoms: list[LineString] = field(default_factory=list)


def bridge_periodic_dashed_segments(
    segments: list[LineString],
    *,
    max_gap_raw: float,
    collinear_tol: float = 1e-3,
) -> tuple[list[LineString], int, float]:
    """Bridges periodic collinear dashed runs (e.g. overhead dashed double-line beams) using UTM-safe local origin.

    Only bridges runs of >= 4 consecutive short dashes along the same collinear ray separated by uniform small gaps
    (gap <= min(max_gap_raw, 1.65 * adjacent dash) and gap CV <= 0.42), preserving genuine structural openings/doorways.
    """
    if len(segments) < 3 or max_gap_raw <= 1e-6:
        return segments, 0, 0.0

    raw_2pt: list[tuple[tuple[float, float], tuple[float, float], int]] = []
    passthrough: list[LineString] = []
    for idx, ls in enumerate(segments):
        coords = list(ls.coords)
        if len(coords) != 2:
            passthrough.append(ls)
            continue
        p1 = (float(coords[0][0]), float(coords[0][1]))
        p2 = (float(coords[1][0]), float(coords[1][1]))
        if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-6:
            raw_2pt.append((p1, p2, idx))

    if len(raw_2pt) < 3:
        return segments, 0, 0.0

    ox, oy = _local_origin_from_segments([(p1, p2) for p1, p2, _ in raw_2pt])
    angle_tol = 2e-3
    rho_tol = max(collinear_tol * 4.0, 1e-3)

    indexed: list[tuple[float, tuple[float, float], tuple[float, float], float, int]] = []
    for p1, p2, idx in raw_2pt:
        q1 = (p1[0] - ox, p1[1] - oy)
        q2 = (p2[0] - ox, p2[1] - oy)
        dx, dy = q2[0] - q1[0], q2[1] - q1[1]
        slen = math.hypot(dx, dy)
        theta = math.atan2(dy, dx) % math.pi
        if abs(theta - math.pi) < angle_tol * 0.5:
            theta = 0.0
        indexed.append((theta, q1, q2, slen, idx))

    indexed.sort(key=lambda x: x[0])
    ang_clusters: list[list[tuple[float, tuple[float, float], tuple[float, float], float, int]]] = [[indexed[0]]]
    for e in indexed[1:]:
        if e[0] - ang_clusters[-1][-1][0] <= angle_tol and e[0] - ang_clusters[-1][0][0] <= angle_tol * 2.5:
            ang_clusters[-1].append(e)
        else:
            ang_clusters.append([e])
    if len(ang_clusters) >= 2 and (math.pi - ang_clusters[-1][-1][0]) + ang_clusters[0][0][0] <= angle_tol:
        ang_clusters[0].extend(ang_clusters.pop())

    out_segs: list[LineString] = list(passthrough)
    bridged_count = 0
    bridged_gap_acc = 0.0

    for a_grp in ang_clusters:
        cx_a = sum(math.cos(2.0 * e[0]) for e in a_grp)
        cy_a = sum(math.sin(2.0 * e[0]) for e in a_grp)
        theta_c = (0.5 * math.atan2(cy_a, cx_a)) % math.pi
        ux, uy = math.cos(theta_c), math.sin(theta_c)

        proj: list[tuple[float, float, float, float, int]] = []
        for _th, q1, q2, slen, idx in a_grp:
            mx, my = 0.5 * (q1[0] + q2[0]), 0.5 * (q1[1] + q2[1])
            rho_m = -mx * uy + my * ux
            t1 = q1[0] * ux + q1[1] * uy
            t2 = q2[0] * ux + q2[1] * uy
            proj.append((rho_m, min(t1, t2), max(t1, t2), slen, idx))
        proj.sort(key=lambda x: x[0])

        r_clusters: list[list[tuple[float, float, float, float, int]]] = [[proj[0]]]
        for item in proj[1:]:
            if item[0] - r_clusters[-1][0][0] <= rho_tol:
                r_clusters[-1].append(item)
            else:
                r_clusters.append([item])

        for entries in r_clusters:
            if len(entries) < 3:
                for e in entries:
                    out_segs.append(segments[e[4]])
                continue
            entries.sort(key=lambda x: x[1])
            n_e = len(entries)
            i = 0
            while i < n_e:
                run = [entries[i]]
                j = i + 1
                while j < n_e:
                    prev_e = run[-1]
                    cur_e = entries[j]
                    gap = cur_e[1] - prev_e[2]
                    cur_len = cur_e[3]
                    prev_len = prev_e[3]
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
                    dlens = sorted(r[3] for r in run)
                    gaps = [max(0.0, run[k + 1][1] - run[k][2]) for k in range(len(run) - 1)]
                    pos_gaps = [g for g in gaps if g > 1e-6]
                    med_d = dlens[len(dlens) // 2]
                    if len(pos_gaps) >= 3 and med_d > 1e-6:
                        mean_g = sum(pos_gaps) / len(pos_gaps)
                        var_g = sum((g - mean_g) ** 2 for g in pos_gaps) / len(pos_gaps)
                        cv_g = math.sqrt(var_g) / max(mean_g, 1e-9)
                        dash_ratio = dlens[-1] / max(dlens[0], 1e-9)
                        if cv_g <= 0.42 and dash_ratio <= 3.0 and mean_g <= 1.5 * med_d:
                            rho_m = sum(r[0] for r in run) / len(run)
                            t_start = run[0][1]
                            t_end = max(r[2] for r in run)
                            bx, by = ox - rho_m * uy, oy + rho_m * ux
                            sp = (bx + t_start * ux, by + t_start * uy)
                            ep = (bx + t_end * ux, by + t_end * uy)
                            out_segs.append(LineString([sp, ep]))
                            bridged_count += len(run)
                            bridged_gap_acc += sum(pos_gaps)
                            did_bridge = True
                if not did_bridge:
                    for r in run:
                        out_segs.append(segments[r[4]])
                i = j

    return out_segs, bridged_count, bridged_gap_acc


def compute_paired_wall_centerlines(
    segments: list[LineString],
    min_thickness_raw: float,
    max_thickness_raw: float,
) -> PairedWallResult:
    """Pairs parallel double-line walls/ducts and 4-line cavity assemblies using UTM-safe coordinates & T-junction compensation."""
    if not segments:
        return PairedWallResult(0.0, 0.0, 0.0, [], 0.0)

    endpoints = _fast_linestring_endpoints(segments)
    valid_ep = [(p1, p2) for p1, p2 in endpoints if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-6]
    if not valid_ep:
        return PairedWallResult(0.0, 0.0, 0.0, [], 0.0)

    ox, oy = _local_origin_from_segments(valid_ep)
    angle_tol = 2e-3
    seg_lengths: list[float] = []
    rel_endpoints: list[tuple[tuple[float, float], tuple[float, float]]] = []
    raw_indexed: list[tuple[float, tuple[float, float], tuple[float, float], int]] = []

    for idx, (p1, p2) in enumerate(endpoints):
        q1 = (p1[0] - ox, p1[1] - oy)
        q2 = (p2[0] - ox, p2[1] - oy)
        rel_endpoints.append((q1, q2))
        dx, dy = q2[0] - q1[0], q2[1] - q1[1]
        slen = math.hypot(dx, dy)
        seg_lengths.append(slen)
        if slen <= 1e-6:
            continue
        theta = math.atan2(dy, dx) % math.pi
        if abs(theta - math.pi) < angle_tol * 0.5:
            theta = 0.0
        raw_indexed.append((theta, q1, q2, idx))

    total_raw_len = sum(seg_lengths)
    if total_raw_len <= 1e-9 or not raw_indexed:
        return PairedWallResult(0.0, 0.0, 0.0, [], 0.0)

    # Sorted-sweep angle clustering (prevents angle bin straddling & wraps 0/pi cleanly)
    raw_indexed.sort(key=lambda x: x[0])
    ang_clusters_raw: list[list[tuple[float, tuple[float, float], tuple[float, float], int]]] = [[raw_indexed[0]]]
    for ent in raw_indexed[1:]:
        if ent[0] - ang_clusters_raw[-1][-1][0] <= angle_tol and ent[0] - ang_clusters_raw[-1][0][0] <= angle_tol * 2.5:
            ang_clusters_raw[-1].append(ent)
        else:
            ang_clusters_raw.append([ent])
    if (
        len(ang_clusters_raw) >= 2
        and (math.pi - ang_clusters_raw[-1][-1][0]) + ang_clusters_raw[0][0][0] <= angle_tol
        and (math.pi - ang_clusters_raw[-1][0][0]) + ang_clusters_raw[0][-1][0] <= angle_tol * 2.5
    ):
        ang_clusters_raw[0].extend(ang_clusters_raw.pop())

    # Build canonical angle groups with local origin-shifted (rho, tmin, tmax, ux, uy, idx)
    # Also store per-group direction (ux, uy) for perpendicular end-cap & T-junction analysis
    angle_groups: list[tuple[float, float, list[tuple[float, float, float, float, float, int]]]] = []
    for a_grp in ang_clusters_raw:
        cx_a = sum(math.cos(2.0 * e[0]) for e in a_grp)
        cy_a = sum(math.sin(2.0 * e[0]) for e in a_grp)
        theta_c = (0.5 * math.atan2(cy_a, cx_a)) % math.pi
        ux, uy = math.cos(theta_c), math.sin(theta_c)
        entries: list[tuple[float, float, float, float, float, int]] = []
        for _th, q1, q2, idx in a_grp:
            mx, my = 0.5 * (q1[0] + q2[0]), 0.5 * (q1[1] + q2[1])
            rho = -mx * uy + my * ux
            t1 = q1[0] * ux + q1[1] * uy
            t2 = q2[0] * ux + q2[1] * uy
            tmin, tmax = (t1, t2) if t1 <= t2 else (t2, t1)
            entries.append((rho, tmin, tmax, ux, uy, idx))
        entries.sort(key=lambda x: x[0])
        angle_groups.append((ux, uy, entries))

    # Pre-detect geometric perpendicular end-cap connectors bridging parallel faces (distinguishes closed ducts
    # from open air gaps & avoids inflating unpaired_run with multi-width duct end-caps)
    endcap_bridges: dict[tuple[int, int], set[int]] = defaultdict(set)
    endcap_seg_ids: set[int] = set()
    # Index short segments (possible end-caps) by endpoints for fast O(N) matching
    short_segs: list[tuple[int, tuple[float, float], tuple[float, float], float, float, float]] = []
    for g_ux, g_uy, entries in angle_groups:
        for _rho, _tmin, _tmax, _, _, idx in entries:
            slen = seg_lengths[idx]
            if min_thickness_raw * 0.85 <= slen <= max_thickness_raw * 1.15:
                q1, q2 = rel_endpoints[idx]
                short_segs.append((idx, q1, q2, slen, g_ux, g_uy))

    if short_segs:
        for g_ux, g_uy, entries in angle_groups:
            # Find short segments roughly perpendicular to (g_ux, g_uy)
            perp_caps = [
                sc for sc in short_segs if abs(sc[4] * g_ux + sc[5] * g_uy) <= 0.12
            ]
            if not perp_caps:
                continue
            # Project perp_cap endpoints into this group's (rho, t) frame
            cap_proj: list[tuple[int, float, float, float, float]] = []
            for c_idx, cq1, cq2, _clen, _, _ in perp_caps:
                r1 = -cq1[0] * g_uy + cq1[1] * g_ux
                r2 = -cq2[0] * g_uy + cq2[1] * g_ux
                t1 = cq1[0] * g_ux + cq1[1] * g_uy
                t2 = cq2[0] * g_ux + cq2[1] * g_uy
                cap_proj.append((c_idx, min(r1, r2), max(r1, r2), 0.5 * (t1 + t2), abs(r2 - r1)))

            n_g = len(entries)
            for i in range(n_g):
                rho_i, s_i, e_i, _, _, idx_i = entries[i]
                for j in range(i + 1, n_g):
                    rho_j, s_j, e_j, _, _, idx_j = entries[j]
                    dist = rho_j - rho_i
                    if dist < min_thickness_raw:
                        continue
                    if dist > max_thickness_raw:
                        break
                    ep_tol = max(0.05 * dist, 2e-3)
                    for c_idx, cr0, cr1, ct, cspan in cap_proj:
                        if c_idx in (idx_i, idx_j):
                            continue
                        if (
                            abs(cspan - dist) <= ep_tol
                            and abs(cr0 - rho_i) <= ep_tol
                            and abs(cr1 - rho_j) <= ep_tol
                            and (
                                (abs(ct - s_i) <= ep_tol and abs(ct - s_j) <= ep_tol)
                                or (abs(ct - e_i) <= ep_tol and abs(ct - e_j) <= ep_tol)
                            )
                        ):
                            pair_k = (idx_i, idx_j) if idx_i < idx_j else (idx_j, idx_i)
                            endcap_bridges[pair_k].add(c_idx)
                            endcap_seg_ids.add(c_idx)

    consumed: dict[int, float] = defaultdict(float)
    centerline_acc = 0.0
    thicknesses: list[float] = []
    pair_widths_acc: list[tuple[float, float]] = []

    # Track emitted centerlines for Stage D T-junction compensation & centerline_geoms output
    # Record: [ux, uy, rho_mid, t_start, t_end, thk, cl_len, idx_a, idx_b, group_idx, pair_width_idx]
    emitted_cl_records: list[list[Any]] = []
    # Track per-face pairing intervals & overhang credits for Stage D Half-1 (split inner-face T-junctions)
    # key=(group_idx, seg_idx) -> list of (rho_mid, s_ov, e_ov, thk, overhang_credit, rec_idx)
    face_pair_intervals: dict[tuple[int, int], list[tuple[float, float, float, float, float, int]]] = defaultdict(list)

    def _local_perp_dist(idx_a: int, idx_b: int, ux_g: float, uy_g: float) -> float:
        qa1, qa2 = rel_endpoints[idx_a]
        qb1, qb2 = rel_endpoints[idx_b]
        ma_x, ma_y = 0.5 * (qa1[0] + qa2[0]), 0.5 * (qa1[1] + qa2[1])
        mb_x, mb_y = 0.5 * (qb1[0] + qb2[0]), 0.5 * (qb1[1] + qb2[1])
        return abs(-(mb_x - ma_x) * uy_g + (mb_y - ma_y) * ux_g)

    for g_idx, (ux_g, uy_g, group) in enumerate(angle_groups):
        n = len(group)

        # Stage A: Periodic Parallel Hatch / Decking / Stair-Tread Rejection
        # Requires >= 7 uniformly spaced parallel strokes (>= 6 uniform gaps, CV <= 0.22) without duct end-caps,
        # so 3 parallel rectangular GI ducts (6 lines) are preserved while 8+ decking/hatch lines are rejected.
        hatch_excluded: set[int] = set()
        if n >= 7:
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
                if len(chain) >= 7 and gaps:
                    # Do not classify closed end-cap duct arrays as hatching
                    has_endcaps = any(
                        (
                            (group[chain[k]][5], group[chain[k + 1]][5])
                            if group[chain[k]][5] < group[chain[k + 1]][5]
                            else (group[chain[k + 1]][5], group[chain[k]][5])
                        )
                        in endcap_bridges
                        for k in range(0, len(chain) - 1, 2)
                    )
                    if not has_endcaps:
                        mean_g = sum(gaps) / len(gaps)
                        if mean_g >= min_thickness_raw * 0.5:
                            var_g = sum((g - mean_g) ** 2 for g in gaps) / len(gaps)
                            cv_g = math.sqrt(var_g) / mean_g
                            if cv_g <= 0.22:
                                for ci in chain:
                                    hatch_excluded.add(group[ci][5])
                                    visited_chain.add(ci)

        emitted_in_group: list[tuple[float, float, float]] = []  # (rho_mid, s_mid, e_mid)
        dup_rho_band = min_thickness_raw * 0.45

        def _dup_overlap_len(
            rho_mid: float,
            s_ov: float,
            e_ov: float,
            _emitted: list[tuple[float, float, float]] = emitted_in_group,
            _band: float = dup_rho_band,
        ) -> float:
            dup_intervals: list[tuple[float, float]] = []
            for prev_rho, prev_s, prev_e in _emitted:
                if abs(prev_rho - rho_mid) <= _band:
                    ds = max(s_ov, prev_s)
                    de = min(e_ov, prev_e)
                    if de > ds + 1e-5:
                        dup_intervals.append((ds, de))
            if not dup_intervals:
                return 0.0
            dup_intervals.sort()
            cs, ce = dup_intervals[0]
            acc = 0.0
            for ns, ne in dup_intervals[1:]:
                if ns <= ce:
                    ce = max(ce, ne)
                else:
                    acc += ce - cs
                    cs, ce = ns, ne
            return acc + (ce - cs)

        def _emit_two_face_pair(
            i: int,
            j: int,
            _grp: list[tuple[float, float, float, float, float, int]] = group,
            _ux: float = ux_g,
            _uy: float = uy_g,
            _gidx: int = g_idx,
            _emitted: list[tuple[float, float, float]] = emitted_in_group,
        ) -> bool:
            nonlocal centerline_acc
            rho_i, s_i, e_i, _, _, idx_i = _grp[i]
            rho_j, s_j, e_j, _, _, idx_j = _grp[j]
            len_i = e_i - s_i
            len_j = e_j - s_j
            if consumed[idx_i] >= len_i * 0.95 or consumed[idx_j] >= len_j * 0.95:
                return False
            dist = _local_perp_dist(idx_i, idx_j, _ux, _uy)
            if dist < min_thickness_raw or dist > max_thickness_raw:
                return False
            s_ov = max(s_i, s_j)
            e_ov = min(e_i, e_j)
            ov_span = e_ov - s_ov
            if ov_span <= max(min_thickness_raw * 0.5, 1e-4):
                return False
            avail_i = max(0.0, seg_lengths[idx_i] - consumed[idx_i])
            avail_j = max(0.0, seg_lengths[idx_j] - consumed[idx_j])
            paired_span = min(ov_span, avail_i, avail_j)
            if paired_span <= 1e-5:
                return False

            # QS Mean-Girth Corner Rule (NRM2/POMI)
            overhang_i = max(0.0, avail_i - paired_span)
            overhang_j = max(0.0, avail_j - paired_span)
            oh_use_i = overhang_i if overhang_i <= 2.5 * dist else 0.0
            oh_use_j = overhang_j if overhang_j <= 2.5 * dist else 0.0
            use_i = paired_span + oh_use_i
            use_j = paired_span + oh_use_j
            cl_add = 0.5 * (use_i + use_j)

            rho_mid = 0.5 * (rho_i + rho_j)
            dup_len = _dup_overlap_len(rho_mid, s_ov, e_ov)
            consumed[idx_i] += use_i
            consumed[idx_j] += use_j
            net_cl = max(0.0, cl_add - dup_len)
            centerline_acc += net_cl
            if net_cl > 1e-5:
                thicknesses.append(round(dist, 4))
                pw_idx = len(pair_widths_acc)
                pair_widths_acc.append((round(dist, 4), round(net_cl, 4)))
                _emitted.append((rho_mid, s_ov, e_ov))
                # Compute effective centerline endpoints along t (mean of outer/inner ends when mitered)
                t_start = 0.5 * (s_i + s_j) if abs(s_i - s_j) <= 2.5 * dist else s_ov
                t_end = 0.5 * (e_i + e_j) if abs(e_i - e_j) <= 2.5 * dist else e_ov
                rec_idx = len(emitted_cl_records)
                emitted_cl_records.append(
                    [_ux, _uy, rho_mid, t_start, t_end, dist, net_cl, idx_i, idx_j, _gidx, pw_idx]
                )
                face_pair_intervals[(_gidx, idx_i)].append((rho_mid, s_ov, e_ov, dist, 0.5 * oh_use_i, rec_idx))
                face_pair_intervals[(_gidx, idx_j)].append((rho_mid, s_ov, e_ov, dist, 0.5 * oh_use_j, rec_idx))
                return True
            return False

        # Build overlapping parallel stacks (connected chains of consecutive overlapping segments in rho)
        # Used by Stage B0 (4-line cavity wall consolidation) & Stage B1 (even-count non-nesting parallel stacks)
        used_in_stack: set[int] = set()
        stacks: list[list[int]] = []
        for i in range(n):
            if i in used_in_stack or group[i][5] in hatch_excluded:
                continue
            stack = [i]
            cur = i
            for nxt in range(i + 1, n):
                if nxt in used_in_stack or group[nxt][5] in hatch_excluded:
                    continue
                rho_c, sc, ec, _, _, _ = group[cur]
                rho_n, sn, en, _, _, _ = group[nxt]
                d_cn = rho_n - rho_c
                if d_cn > max_thickness_raw:
                    break
                if d_cn < min_thickness_raw * 0.45:
                    continue
                ov_cn = min(ec, en) - max(sc, sn)
                min_l = min(ec - sc, en - sn)
                if min_l > 1e-5 and ov_cn >= min_l * 0.45:
                    stack.append(nxt)
                    cur = nxt
            if len(stack) >= 4:
                stacks.append(stack)
                used_in_stack.update(stack)

        # Stage B0: 4-Line Cavity Wall Assembly Consolidation
        # Consolidates concentric 4-line masonry cavity walls (outer leaf + narrow air cavity + inner leaf) into ONE
        # centerline with total outer-to-outer thickness and all 4 faces consumed (pair_ratio = 1.0), while rejecting
        # 2 distinct parallel walls/ducts separated by a wider chase or closed with separate end-caps.
        for stack in stacks:
            if len(stack) != 4:
                continue
            i0, i1, i2, i3 = stack
            rho0, s0, e0, _, _, idx0 = group[i0]
            idx1 = group[i1][5]
            idx2 = group[i2][5]
            rho3, s3, e3, _, _, idx3 = group[i3]

            # If end-caps separately close (0,1) or (2,3), these are 2 distinct closed ducts, NOT a cavity wall
            pk01 = (idx0, idx1) if idx0 < idx1 else (idx1, idx0)
            pk23 = (idx2, idx3) if idx2 < idx3 else (idx3, idx2)
            if pk01 in endcap_bridges or pk23 in endcap_bridges:
                continue

            g01 = _local_perp_dist(idx0, idx1, ux_g, uy_g)
            g12 = _local_perp_dist(idx1, idx2, ux_g, uy_g)
            g23 = _local_perp_dist(idx2, idx3, ux_g, uy_g)
            total_thk = _local_perp_dist(idx0, idx3, ux_g, uy_g)
            max_leaf = max(g01, g23)
            min_leaf = min(g01, g23)

            is_cavity = (
                min_thickness_raw <= g01 <= max_thickness_raw
                and min_thickness_raw <= g23 <= max_thickness_raw
                and min_thickness_raw * 0.45 <= g12 <= min(max_thickness_raw * 0.22, min_thickness_raw * 2.15)
                and g12 <= max_leaf * 1.10
                and total_thk <= max(max_thickness_raw * 0.75, min_thickness_raw * 9.0)
                and min_leaf >= 0.35 * max_leaf
            )
            if not is_cavity:
                continue

            s_ov = max(s0, s3)
            e_ov = min(e0, e3)
            ov_03 = e_ov - s_ov
            if ov_03 <= max(min_thickness_raw * 0.5, 1e-4):
                continue

            avail0 = max(0.0, seg_lengths[idx0] - consumed[idx0])
            avail1 = max(0.0, seg_lengths[idx1] - consumed[idx1])
            avail2 = max(0.0, seg_lengths[idx2] - consumed[idx2])
            avail3 = max(0.0, seg_lengths[idx3] - consumed[idx3])
            paired_span = min(ov_03, avail0, avail3)
            if paired_span <= 1e-5:
                continue

            oh0 = max(0.0, avail0 - paired_span)
            oh3 = max(0.0, avail3 - paired_span)
            use0 = paired_span + (oh0 if oh0 <= 2.5 * total_thk else 0.0)
            use3 = paired_span + (oh3 if oh3 <= 2.5 * total_thk else 0.0)
            cl_add = 0.5 * (use0 + use3)

            rho_mid = 0.5 * (rho0 + rho3)
            dup_len = _dup_overlap_len(rho_mid, s_ov, e_ov)
            consumed[idx0] += use0
            consumed[idx3] += use3
            consumed[idx1] += min(avail1, max(use0, use3))
            consumed[idx2] += min(avail2, max(use0, use3))
            net_cl = max(0.0, cl_add - dup_len)
            centerline_acc += net_cl
            if net_cl > 1e-5:
                thicknesses.append(round(total_thk, 4))
                pw_idx = len(pair_widths_acc)
                pair_widths_acc.append((round(total_thk, 4), round(net_cl, 4)))
                emitted_in_group.append((rho_mid, s_ov, e_ov))
                t_start = 0.5 * (s0 + s3) if abs(s0 - s3) <= 2.5 * total_thk else s_ov
                t_end = 0.5 * (e0 + e3) if abs(e0 - e3) <= 2.5 * total_thk else e_ov
                emitted_cl_records.append(
                    [ux_g, uy_g, rho_mid, t_start, t_end, total_thk, net_cl, idx0, idx3, g_idx, pw_idx]
                )

        # Stage B1a: Pair end-cap bridged face pairs first (unambiguous closed ducts / wall segments)
        if endcap_bridges:
            idx_to_pos = {group[pos][5]: pos for pos in range(n) if group[pos][5] not in hatch_excluded}
            for (a_id, b_id) in sorted(endcap_bridges.keys()):
                if a_id in idx_to_pos and b_id in idx_to_pos:
                    _emit_two_face_pair(idx_to_pos[a_id], idx_to_pos[b_id])

        # Stage B1b: Even-count non-nesting parallel stacks (2 walls w/ chase, 2 corridor ducts w/ air gap,
        # 3 corridor rack ducts, 4 parallel pipes -> pair (0,1), (2,3), (4,5) instead of pairing interior air gaps!)
        for stack in stacks:
            if len(stack) % 2 != 0:
                continue
            unconsumed_stack = [
                pos for pos in stack if consumed[group[pos][5]] < (group[pos][2] - group[pos][1]) * 0.95
            ]
            if len(unconsumed_stack) < 4 or len(unconsumed_stack) % 2 != 0:
                continue
            valid_even_parity = True
            for k in range(0, len(unconsumed_stack), 2):
                p_a = unconsumed_stack[k]
                p_b = unconsumed_stack[k + 1]
                d_ab = _local_perp_dist(group[p_a][5], group[p_b][5], ux_g, uy_g)
                ov_ab = min(group[p_a][2], group[p_b][2]) - max(group[p_a][1], group[p_b][1])
                if not (min_thickness_raw <= d_ab <= max_thickness_raw and ov_ab > max(min_thickness_raw * 0.5, 1e-4)):
                    valid_even_parity = False
                    break
            if valid_even_parity:
                for k in range(0, len(unconsumed_stack), 2):
                    _emit_two_face_pair(unconsumed_stack[k], unconsumed_stack[k + 1])

        # Stage B2: Nearest-First Mutual Optimal Pairing for all remaining unconsumed segments
        cand_pairs: list[tuple[float, float, int, int]] = []
        for i in range(n):
            rho_i, s_i, e_i, _, _, idx_i = group[i]
            if idx_i in hatch_excluded or consumed[idx_i] >= (e_i - s_i) * 0.95:
                continue
            for j in range(i + 1, n):
                rho_j, s_j, e_j, _, _, idx_j = group[j]
                if idx_j in hatch_excluded or consumed[idx_j] >= (e_j - s_j) * 0.95:
                    continue
                if rho_j - rho_i > max_thickness_raw * 1.05:
                    break
                dist = _local_perp_dist(idx_i, idx_j, ux_g, uy_g)
                if dist < min_thickness_raw or dist > max_thickness_raw:
                    continue
                ov = min(e_i, e_j) - max(s_i, s_j)
                if ov > max(min_thickness_raw * 0.5, 1e-4):
                    cand_pairs.append((dist, -ov, i, j))
        cand_pairs.sort(key=lambda t: (t[0], t[1]))

        for _dist, _neg_ov, i, j in cand_pairs:
            _emit_two_face_pair(i, j)

    # Stage D: T-Junction Centerline Continuity & Stub Extension Compensation
    # Eliminates the -1.0 * wall_thickness shortfall at T-junctions without altering L-corner mean-girth rooms.
    def _cl_endpoint_xy(rec: list[Any], at_end: bool) -> tuple[float, float]:
        ux_r, uy_r, rho_r, ts_r, te_r = rec[0], rec[1], rec[2], rec[3], rec[4]
        t_val = te_r if at_end else ts_r
        return (-rho_r * uy_r + t_val * ux_r, rho_r * ux_r + t_val * uy_r)

    # Stage D1: Main-wall split inner-face T-junction gap bridging along unbroken continuous opposite face
    for ivs in face_pair_intervals.values():
        if len(ivs) < 2:
            continue
        # Group intervals on the same wall line (same rho_mid)
        ivs_sorted = sorted(ivs, key=lambda x: x[1])
        first_rec = emitted_cl_records[ivs_sorted[0][5]]
        ux_m, uy_m = first_rec[0], first_rec[1]
        total_t_gaps = 0.0
        total_oh_credited = sum(x[4] for x in ivs_sorted)
        merged_pairs_in_face: list[tuple[int, int, float]] = []
        for k in range(len(ivs_sorted) - 1):
            rm_a, _sa, ea, thk_a, _oha, rec_a = ivs_sorted[k]
            rm_b, sb, _eb, thk_b, _ohb, rec_b = ivs_sorted[k + 1]
            if abs(rm_a - rm_b) > max(0.08 * max(thk_a, thk_b), 2e-3):
                continue
            gap = sb - ea
            thk_m = 0.5 * (thk_a + thk_b)
            if not (min_thickness_raw * 0.45 <= gap <= max_thickness_raw * 1.25):
                continue
            # Check if a perpendicular emitted centerline terminates at this split inner-face gap
            t_gap_mid = 0.5 * (ea + sb)
            gx = -rm_a * uy_m + t_gap_mid * ux_m
            gy = rm_a * ux_m + t_gap_mid * uy_m
            has_perp_stub = False
            for r_other in emitted_cl_records:
                if abs(r_other[0] * ux_m + r_other[1] * uy_m) > 0.15:
                    continue
                for at_end in (False, True):
                    px, py = _cl_endpoint_xy(r_other, at_end)
                    if math.hypot(px - gx, py - gy) <= max(0.85 * thk_m, 0.05):
                        has_perp_stub = True
                        break
                if has_perp_stub:
                    break
            if has_perp_stub:
                total_t_gaps += gap
                merged_pairs_in_face.append((rec_a, rec_b, gap))

        if total_t_gaps > 1e-5:
            extra_main = max(0.0, total_t_gaps - total_oh_credited)
            if extra_main > 1e-5:
                centerline_acc += extra_main
                pw_idx0 = first_rec[10]
                old_w, old_l = pair_widths_acc[pw_idx0]
                pair_widths_acc[pw_idx0] = (old_w, round(old_l + extra_main, 4))
            # Extend main centerline interval across the bridged T-junction gap so D2 sees continuous main CL
            for rec_a, rec_b, _gap in merged_pairs_in_face:
                emitted_cl_records[rec_a][4] = max(emitted_cl_records[rec_a][4], emitted_cl_records[rec_b][3])

    # Stage D2: Perpendicular stub centerline extension from main wall face to main wall centerline (+0.5 * thk_main)
    for rec_idx, stub in enumerate(emitted_cl_records):
        ux_s, uy_s = stub[0], stub[1]
        for at_end in (False, True):
            px, py = _cl_endpoint_xy(stub, at_end)
            out_ux, out_uy = (ux_s, uy_s) if at_end else (-ux_s, -uy_s)
            best_ext = 0.0
            for m_idx, main in enumerate(emitted_cl_records):
                if m_idx == rec_idx:
                    continue
                ux_m, uy_m, rho_m, ts_m, te_m, thk_m = main[0], main[1], main[2], main[3], main[4], main[5]
                if abs(ux_s * ux_m + uy_s * uy_m) > 0.15:
                    continue
                # Project stub endpoint onto main wall centerline
                t_q = px * ux_m + py * uy_m
                # Must hit strictly inside main wall's span (rejects L-corners & distant endpoints)
                if not (ts_m + 0.25 * thk_m <= t_q <= te_m - 0.25 * thk_m):
                    continue
                qx = -rho_m * uy_m + t_q * ux_m
                qy = rho_m * ux_m + t_q * uy_m
                vx, vy = qx - px, qy - py
                d_pq = math.hypot(vx, vy)
                # Must sit right on the main wall face (~0.5 * thk_m from main CL, NEVER 0.0 at L-corner)
                if not (0.30 * thk_m <= d_pq <= 0.75 * thk_m):
                    continue
                # Stub outward tangent must point directly toward main wall centerline
                if (out_ux * vx + out_uy * vy) >= 0.85 * d_pq and (best_ext == 0.0 or d_pq < best_ext):
                    best_ext = d_pq
            if best_ext > 1e-5:
                centerline_acc += best_ext
                if at_end:
                    stub[4] += best_ext
                else:
                    stub[3] -= best_ext
                stub[6] += best_ext
                pw_idx_s = stub[10]
                old_w, old_l = pair_widths_acc[pw_idx_s]
                pair_widths_acc[pw_idx_s] = (old_w, round(old_l + best_ext, 4))

    paired_both_faces = sum(consumed.values())
    unique_thks = sorted({round(t, 3) for t in thicknesses})
    median_thk = sorted(thicknesses)[len(thicknesses) // 2] if thicknesses else 0.0

    # Collect endpoints of paired segments to detect unindexed end-caps matching any detected thickness
    paired_ep_pts: list[tuple[float, float]] = []
    for idx, slen in enumerate(seg_lengths):
        if consumed[idx] > 1e-5 and slen > 1e-6:
            q1, q2 = rel_endpoints[idx]
            paired_ep_pts.append(q1)
            paired_ep_pts.append(q2)

    unpaired_run = 0.0
    for idx, slen in enumerate(seg_lengths):
        rem = max(0.0, slen - consumed[idx])
        if rem > 1e-5:
            if idx in endcap_seg_ids:
                continue
            if median_thk > 0 and abs(rem - median_thk) <= median_thk * 0.20:
                continue
            if consumed[idx] <= 1e-5 and unique_thks:
                # Skip multi-width end-caps touching paired faces whose length matches any detected wall/duct width
                matched_thk = next((t for t in unique_thks if abs(rem - t) <= max(t * 0.15, 2e-3)), 0.0)
                if matched_thk > 0 and paired_ep_pts:
                    q1, q2 = rel_endpoints[idx]
                    ep_t = max(matched_thk * 0.15, 5e-3)
                    touches_1 = any(math.hypot(q1[0] - px, q1[1] - py) <= ep_t for px, py in paired_ep_pts)
                    touches_2 = any(math.hypot(q2[0] - px, q2[1] - py) <= ep_t for px, py in paired_ep_pts)
                    if touches_1 and touches_2:
                        continue
            unpaired_run += rem

    paired_geoms = [segments[idx] for idx, slen in enumerate(seg_lengths) if consumed[idx] > 1e-5 and slen > 1e-6]
    cl_geoms: list[LineString] = []
    for rec in emitted_cl_records:
        p_s = _cl_endpoint_xy(rec, False)
        p_e = _cl_endpoint_xy(rec, True)
        cl_geoms.append(LineString([(ox + p_s[0], oy + p_s[1]), (ox + p_e[0], oy + p_e[1])]))

    return PairedWallResult(
        centerline_length=centerline_acc + unpaired_run,
        paired_segments_length=centerline_acc,
        unpaired_segments_length=unpaired_run,
        detected_thicknesses=unique_thks[:8],
        pair_ratio=round(min(1.0, paired_both_faces / total_raw_len), 4),
        paired_geoms=paired_geoms,
        pair_widths_raw=pair_widths_acc,
        consumed_faces_length=paired_both_faces,
        centerline_geoms=cl_geoms,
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
            p_fixed, _ = _repair_polygon_valid(p)
            p = p_fixed  # type: ignore[assignment]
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
    v_bounds = [v.bounds for v in valid]
    for i in range(len(valid)):
        pt = valid[i].representative_point()
        bi = v_bounds[i]
        d = 0
        for j in range(i):
            bj = v_bounds[j]
            if (
                valid[j].area > valid[i].area * 1.001
                and bj[0] <= bi[0] + 1e-6
                and bj[1] <= bi[1] + 1e-6
                and bj[2] >= bi[2] - 1e-6
                and bj[3] >= bi[3] - 1e-6
                and valid[j].contains(pt)
            ):
                d += 1
        depths[i] = d

    acc_nz: Any = None
    # Group by parity cleanly so large multi-hole hatches execute one batch difference per level
    max_depth = max(depths) if depths else 0
    for lvl in range(max_depth + 1):
        lvl_polys = [valid[i] for i in range(len(valid)) if depths[i] == lvl]
        if not lvl_polys:
            continue
        lvl_union = lvl_polys[0] if len(lvl_polys) == 1 else unary_union(lvl_polys)
        try:
            if lvl % 2 == 0:
                acc_nz = lvl_union if acc_nz is None else acc_nz.union(lvl_union)
            elif acc_nz is not None:
                acc_nz = acc_nz.difference(lvl_union)
        except Exception:
            for poly in lvl_polys:
                try:
                    if lvl % 2 == 0:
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


@dataclass
class NestedPolygonIslandResult:
    item: ExtractedGeomItem
    gross_geom: BaseGeometry
    net_geom: BaseGeometry
    gross_area_raw: float
    deducted_area_raw: float
    net_area_raw: float
    deducted_hole_geoms: list[BaseGeometry] = field(default_factory=list)
    deducted_hole_handles: list[str] = field(default_factory=list)
    skipped_small_void_areas_raw: list[float] = field(default_factory=list)
    skipped_small_void_handles: list[str] = field(default_factory=list)


def subtract_nested_island_polygons(
    items: list[ExtractedGeomItem],
    *,
    min_void_area_raw: float = 0.0,
    strict_gt: bool = False,
    containment_tol: float = 1e-6,
) -> list[NestedPolygonIslandResult]:
    """Detects strictly nested island/void polygons (even-odd parity) and subtracts MOM-qualifying voids.

    Works uniformly on both:
    - Closed-polyline slabs/roads/rooms with separate inner void polylines on the same layer, AND
    - Single DXF HATCH / compound PDF fill polygons carrying built-in interior holes (hole_geoms / geom.interiors).
    """
    if not items:
        return []

    def _void_qualifies(area_raw: float) -> bool:
        if area_raw <= 1e-9:
            return False
        if min_void_area_raw <= 0.0:
            return True
        if strict_gt:
            return area_raw > min_void_area_raw + 1e-9
        return area_raw >= min_void_area_raw - 1e-9

    # Clean polygonal geometry per item
    cleaned: list[tuple[int, ExtractedGeomItem, BaseGeometry, float]] = []
    for orig_idx, it in enumerate(items):
        g = it.geom
        if g is None or g.is_empty:
            continue
        if not g.is_valid:
            g, _ = _repair_polygon_valid(g)
        pg = _extract_polygonal_geom(g)
        if pg is None or pg.is_empty or pg.area <= 1e-9:
            continue
        # For HATCH or holed Polygon items, use exterior gross envelope for containment hierarchy
        outer_env = pg
        if it.hole_geoms or (isinstance(pg, Polygon) and pg.interiors):
            if isinstance(pg, Polygon) and len(pg.exterior.coords) >= 4:
                outer_env = Polygon(pg.exterior.coords[:-1])
            elif isinstance(pg, MultiPolygon):
                outer_env = unary_union([Polygon(s.exterior.coords[:-1]) for s in pg.geoms if len(s.exterior.coords) >= 4])
        cleaned.append((orig_idx, it, outer_env, float(outer_env.area)))

    if not cleaned:
        return []

    # Sort descending by gross outer area (tie-break by original index for strict determinism)
    cleaned.sort(key=lambda t: (-t[3], t[0]))
    n = len(cleaned)
    envs = [t[2] for t in cleaned]
    env_bounds = [g.bounds for g in envs]
    tree = STRtree(envs)

    # Strict containment hierarchy: find direct smallest enclosing ancestor for each polygon
    direct_parent: list[int] = [-1] * n
    depths: list[int] = [0] * n
    for i in range(n):
        gi = envs[i]
        bi = env_bounds[i]
        ai = cleaned[i][3]
        rep_i = gi.representative_point()
        ancestors: list[int] = []
        for cand_j in tree.query(gi):
            j = int(cand_j)
            if j >= i:
                continue
            aj = cleaned[j][3]
            if aj <= ai * (1.0 + 1e-4):
                continue
            bj = env_bounds[j]
            if (
                bj[0] <= bi[0] + containment_tol
                and bj[1] <= bi[1] + containment_tol
                and bj[2] >= bi[2] - containment_tol
                and bj[3] >= bi[3] - containment_tol
                and envs[j].contains(rep_i)
            ):
                try:
                    inter_a = envs[j].intersection(gi).area
                    if inter_a >= ai * (1.0 - 1e-3):
                        ancestors.append(j)
                except Exception:
                    continue
        if ancestors:
            depths[i] = len(ancestors)
            # Smallest-area ancestor is the direct parent (highest index in descending area order)
            direct_parent[i] = max(ancestors)

    children_by_parent: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        if direct_parent[i] != -1:
            children_by_parent[direct_parent[i]].append(i)

    out_with_orig_idx: list[tuple[int, NestedPolygonIslandResult]] = []

    for i in range(n):
        if depths[i] % 2 != 0:
            # Odd-depth item is a void/hole absorbed by its direct even-depth parent
            continue
        orig_idx, it, gross_geom, gross_area = cleaned[i]
        net_geom: BaseGeometry = gross_geom
        ded_geoms: list[BaseGeometry] = []
        ded_handles: list[str] = []
        skip_areas: list[float] = []
        skip_handles: list[str] = []

        # 1. Separate child polygon voids (depth + 1) contained strictly inside this polygon
        child_hole_idxs = children_by_parent.get(i, [])
        qualifying_holes: list[BaseGeometry] = []
        for c_idx in child_hole_idxs:
            _c_orig, c_it, c_geom, c_area = cleaned[c_idx]
            # If this hole itself contains even-depth islands (depth + 2), net opening area is hole minus those islands
            grandchild_idxs = children_by_parent.get(c_idx, [])
            eff_hole_area = c_area
            if grandchild_idxs:
                gc_union = unary_union([envs[g_idx] for g_idx in grandchild_idxs])
                eff_hole_area = max(0.0, c_area - float(gc_union.area))
            if _void_qualifies(eff_hole_area):
                qualifying_holes.append(c_geom)
                ded_geoms.append(c_geom)
                ded_handles.append(c_it.root_handle)
            else:
                skip_areas.append(eff_hole_area)
                skip_handles.append(c_it.root_handle)

        # 2. Built-in interior holes on DXF HATCH or compound PDF fill Polygons
        builtin_holes: list[BaseGeometry] = []
        if it.hole_geoms:
            builtin_holes = [hg for hg in it.hole_geoms if hg is not None and not hg.is_empty and hg.area > 1e-9]
        elif it.geom is not None:
            if isinstance(it.geom, Polygon) and it.geom.interiors:
                builtin_holes = [Polygon(h.coords[:-1]) for h in it.geom.interiors if len(h.coords) >= 4]
            elif isinstance(it.geom, MultiPolygon):
                for sub in it.geom.geoms:
                    for h in sub.interiors:
                        if len(h.coords) >= 4:
                            builtin_holes.append(Polygon(h.coords[:-1]))

        for h_idx, h_poly in enumerate(builtin_holes):
            ha = float(h_poly.area)
            # Avoid duplicating a built-in hole if an explicit separate child polyline already covered it
            already_covered = any(
                qh.intersects(h_poly) and qh.intersection(h_poly).area >= ha * 0.90 for qh in qualifying_holes
            )
            if already_covered:
                continue
            if _void_qualifies(ha):
                qualifying_holes.append(h_poly)
                ded_geoms.append(h_poly)
                ded_handles.append(f"{it.root_handle}_H{h_idx + 1}")
            else:
                skip_areas.append(ha)
                skip_handles.append(f"{it.root_handle}_H{h_idx + 1}")

        if qualifying_holes:
            try:
                holes_union = qualifying_holes[0] if len(qualifying_holes) == 1 else unary_union(qualifying_holes)
                diff_geom = gross_geom.difference(holes_union)
                extracted_net = _extract_polygonal_geom(diff_geom)
                net_geom = extracted_net if extracted_net is not None else Polygon([])
            except Exception:
                for qh in qualifying_holes:
                    try:
                        net_geom = net_geom.difference(qh)
                    except Exception:
                        continue

        net_area = float(net_geom.area) if (net_geom is not None and not net_geom.is_empty) else 0.0
        ded_area = max(0.0, gross_area - net_area)
        out_with_orig_idx.append(
            (
                orig_idx,
                NestedPolygonIslandResult(
                    item=it,
                    gross_geom=gross_geom,
                    net_geom=net_geom,
                    gross_area_raw=gross_area,
                    deducted_area_raw=ded_area,
                    net_area_raw=net_area,
                    deducted_hole_geoms=ded_geoms,
                    deducted_hole_handles=ded_handles,
                    skipped_small_void_areas_raw=skip_areas,
                    skipped_small_void_handles=skip_handles,
                ),
            )
        )

    out_with_orig_idx.sort(key=lambda t: t[0])
    return [res for _, res in out_with_orig_idx]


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
                g, _ = _repair_polygon_valid(g)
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
                    p_try: BaseGeometry = Polygon(it.geom.coords)
                    if not p_try.is_valid:
                        p_try, _ = _repair_polygon_valid(p_try)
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
    if dedup_overlaps:
        base_segs = ov.merged_segments
    else:
        raw_ls: list[LineString] = []
        for it in straight_items:
            raw_ls.extend(_iter_boundary_linestrings(it.geom))
        base_segs = _explode_linestrings_to_segments(raw_ls)

    # Bridge periodic collinear dashed double-line beams/walls without bridging genuine door/window openings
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
    curved_pair_widths: list[tuple[float, float]] = []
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
                c_cl = 0.5 * (ci.length + cj.length)
                curved_paired_len += c_cl
                curved_thks.append(round(best_d, 3))
                curved_pair_widths.append((round(best_d, 4), round(c_cl, 4)))
                curved_paired_geoms.extend([ci, cj])
        for i, ci in enumerate(curved_chains):
            if i not in used_c:
                curved_unpaired_len += ci.length

    total_paired = pw_straight.paired_segments_length + curved_paired_len
    total_unpaired = pw_straight.unpaired_segments_length + curved_unpaired_len
    total_raw_faces = sum(s.length for s in base_segs) + sum(c.length for c in curved_chains)
    # Preserve actual consumed face lengths (critical for 4-line cavity walls where 4 faces map to 1 centerline!)
    straight_consumed = (
        pw_straight.consumed_faces_length
        if pw_straight.consumed_faces_length > 0.0
        else (pw_straight.paired_segments_length * 2.0)
    )
    paired_faces_sum = straight_consumed + (curved_paired_len * 2.0)
    combined_ratio = round(min(1.0, paired_faces_sum / max(total_raw_faces, 1e-9)), 4) if total_raw_faces > 1e-9 else 0.0
    combined_thks = sorted(set(pw_straight.detected_thicknesses + curved_thks))[:8]
    combined_paired_geoms = list(pw_straight.paired_geoms) + curved_paired_geoms
    combined_pair_widths = list(pw_straight.pair_widths_raw) + curved_pair_widths

    combined_pw = PairedWallResult(
        centerline_length=total_paired + total_unpaired,
        paired_segments_length=total_paired,
        unpaired_segments_length=total_unpaired,
        detected_thicknesses=combined_thks,
        pair_ratio=combined_ratio,
        paired_geoms=combined_paired_geoms,
        bridged_dash_segments=bridged_dashes,
        bridged_gap_length=bridged_gap_len,
        pair_widths_raw=combined_pair_widths,
        consumed_faces_length=paired_faces_sum,
        centerline_geoms=list(pw_straight.centerline_geoms),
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
