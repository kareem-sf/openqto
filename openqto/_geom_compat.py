"""Geometry compatibility layer: uses Shapely when available, with a built-in pure-Python 2D fallback for offline sandboxes."""

from __future__ import annotations

import math
import os
from collections.abc import Iterable, Sequence
from typing import Any

_FORCE_PURE = os.environ.get("OPENQTO_FORCE_PURE_GEOM", "").strip().lower() in ("1", "true", "yes")

HAS_SHAPELY = False
if not _FORCE_PURE:
    try:
        from shapely.geometry import LineString, MultiLineString, MultiPolygon, Point, Polygon, box  # type: ignore[import-not-found]
        from shapely.geometry.base import BaseGeometry  # type: ignore[import-not-found]
        from shapely.ops import unary_union  # type: ignore[import-not-found]
        from shapely.strtree import STRtree  # type: ignore[import-not-found]

        HAS_SHAPELY = True
    except ImportError:
        HAS_SHAPELY = False


if not HAS_SHAPELY:
    _EPS = 1e-9

    def _to_xy(pt: Any) -> tuple[float, float]:
        if isinstance(pt, Point):
            return (pt.x, pt.y)
        return (float(pt[0]), float(pt[1]))

    def _bounds_intersect(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
        return not (a[2] < b[0] - _EPS or a[0] > b[2] + _EPS or a[3] < b[1] - _EPS or a[1] > b[3] + _EPS)

    def _ring_signed_area(pts: Sequence[tuple[float, float]]) -> float:
        n = len(pts)
        if n < 3:
            return 0.0
        s = 0.0
        for i in range(n):
            x1, y1 = pts[i]
            x2, y2 = pts[(i + 1) % n]
            s += x1 * y2 - x2 * y1
        return 0.5 * s

    def _ring_perimeter(pts: Sequence[tuple[float, float]]) -> float:
        n = len(pts)
        if n < 2:
            return 0.0
        total = 0.0
        for i in range(n - 1):
            total += math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
        return total

    def _point_to_seg_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        if l2 <= 1e-18:
            return math.hypot(px - ax, py - ay)
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
        return math.hypot(px - (ax + t * dx), py - (ay + t * dy))

    def _point_in_ring(px: float, py: float, ring: Sequence[tuple[float, float]]) -> bool:
        inside = False
        n = len(ring)
        if n < 3:
            return False
        j = n - 1
        for i in range(n):
            xi, yi = ring[i]
            xj, yj = ring[j]
            if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / ((yj - yi) or 1e-18) + xi):
                inside = not inside
            j = i
        return inside

    def _orient(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
        return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)

    def _on_segment(ax: float, ay: float, bx: float, by: float, px: float, py: float) -> bool:
        return (
            min(ax, bx) - _EPS <= px <= max(ax, bx) + _EPS
            and min(ay, by) - _EPS <= py <= max(ay, by) + _EPS
        )

    def _segs_intersect(
        a: tuple[float, float],
        b: tuple[float, float],
        c: tuple[float, float],
        d: tuple[float, float],
    ) -> bool:
        o1 = _orient(a[0], a[1], b[0], b[1], c[0], c[1])
        o2 = _orient(a[0], a[1], b[0], b[1], d[0], d[1])
        o3 = _orient(c[0], c[1], d[0], d[1], a[0], a[1])
        o4 = _orient(c[0], c[1], d[0], d[1], b[0], b[1])
        if ((o1 > _EPS and o2 < -_EPS) or (o1 < -_EPS and o2 > _EPS)) and (
            (o3 > _EPS and o4 < -_EPS) or (o3 < -_EPS and o4 > _EPS)
        ):
            return True
        if abs(o1) <= _EPS and _on_segment(a[0], a[1], b[0], b[1], c[0], c[1]):
            return True
        if abs(o2) <= _EPS and _on_segment(a[0], a[1], b[0], b[1], d[0], d[1]):
            return True
        if abs(o3) <= _EPS and _on_segment(c[0], c[1], d[0], d[1], a[0], a[1]):
            return True
        return abs(o4) <= _EPS and _on_segment(c[0], c[1], d[0], d[1], b[0], b[1])

    def _is_convex_ccw(ring: list[tuple[float, float]]) -> tuple[bool, list[tuple[float, float]]]:
        pts = ring[:-1] if len(ring) >= 2 and ring[0] == ring[-1] else list(ring)
        if len(pts) < 3:
            return False, pts
        if _ring_signed_area(pts) < 0:
            pts = list(reversed(pts))
        n = len(pts)
        for i in range(n):
            a, b, c = pts[i], pts[(i + 1) % n], pts[(i + 2) % n]
            if _orient(a[0], a[1], b[0], b[1], c[0], c[1]) < -1e-7:
                return False, pts
        return True, pts

    def _clip_polygon_sutherland_hodgman(
        subject: Sequence[tuple[float, float]],
        clip_ccw: Sequence[tuple[float, float]],
    ) -> list[tuple[float, float]]:
        output = list(subject[:-1] if len(subject) >= 2 and subject[0] == subject[-1] else subject)
        if not output:
            return []
        m = len(clip_ccw)
        for i in range(m):
            cp1 = clip_ccw[i]
            cp2 = clip_ccw[(i + 1) % m]
            input_list = output
            output = []
            if not input_list:
                break
            s = input_list[-1]
            for e in input_list:
                e_in = _orient(cp1[0], cp1[1], cp2[0], cp2[1], e[0], e[1]) >= -1e-9
                s_in = _orient(cp1[0], cp1[1], cp2[0], cp2[1], s[0], s[1]) >= -1e-9
                if e_in:
                    if not s_in:
                        output.append(_line_intersection(s, e, cp1, cp2))
                    output.append(e)
                elif s_in:
                    output.append(_line_intersection(s, e, cp1, cp2))
                s = e
        return output

    def _line_intersection(
        p1: tuple[float, float],
        p2: tuple[float, float],
        p3: tuple[float, float],
        p4: tuple[float, float],
    ) -> tuple[float, float]:
        x1, y1 = p1
        x2, y2 = p2
        x3, y3 = p3
        x4, y4 = p4
        denom = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
        if abs(denom) < 1e-18:
            return p2
        px = ((x1 * y2 - y1 * x2) * (x3 - x4) - (x1 - x2) * (x3 * y4 - y3 * x4)) / denom
        py = ((x1 * y2 - y1 * x2) * (y3 - y4) - (y1 - y2) * (x3 * y4 - y3 * x4)) / denom
        return (px, py)

    def _clip_ring_halfplane(
        ring: Sequence[tuple[float, float]],
        cp1: tuple[float, float],
        cp2: tuple[float, float],
        *,
        keep_left: bool = True,
    ) -> list[tuple[float, float]]:
        pts = list(ring[:-1] if len(ring) >= 2 and ring[0] == ring[-1] else ring)
        if len(pts) < 3:
            return []
        sign = 1.0 if keep_left else -1.0
        out: list[tuple[float, float]] = []
        s = pts[-1]
        for e in pts:
            e_in = sign * _orient(cp1[0], cp1[1], cp2[0], cp2[1], e[0], e[1]) >= -1e-9
            s_in = sign * _orient(cp1[0], cp1[1], cp2[0], cp2[1], s[0], s[1]) >= -1e-9
            if e_in:
                if not s_in:
                    out.append(_line_intersection(s, e, cp1, cp2))
                out.append(e)
            elif s_in:
                out.append(_line_intersection(s, e, cp1, cp2))
            s = e
        # Collapse consecutive near-identical vertices
        clean: list[tuple[float, float]] = []
        for p in out:
            if not clean or math.hypot(p[0] - clean[-1][0], p[1] - clean[-1][1]) > 1e-9:
                clean.append(p)
        if len(clean) >= 2 and math.hypot(clean[0][0] - clean[-1][0], clean[0][1] - clean[-1][1]) <= 1e-9:
            clean.pop()
        return clean if len(clean) >= 3 and abs(_ring_signed_area(clean)) > 1e-11 else []

    def _convex_hull_ring(pts: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
        uniq = sorted({(round(p[0], 9), round(p[1], 9)): p for p in pts}.values())
        if len(uniq) <= 2:
            return uniq
        lower: list[tuple[float, float]] = []
        for p in uniq:
            while len(lower) >= 2 and _orient(lower[-2][0], lower[-2][1], lower[-1][0], lower[-1][1], p[0], p[1]) <= 1e-12:
                lower.pop()
            lower.append(p)
        upper: list[tuple[float, float]] = []
        for p in reversed(uniq):
            while len(upper) >= 2 and _orient(upper[-2][0], upper[-2][1], upper[-1][0], upper[-1][1], p[0], p[1]) <= 1e-12:
                upper.pop()
            upper.append(p)
        return lower[:-1] + upper[:-1]

    def _ear_clip_ccw(ring: Sequence[tuple[float, float]]) -> list[list[tuple[float, float]]]:
        pts = list(ring[:-1] if len(ring) >= 2 and ring[0] == ring[-1] else ring)
        # Remove consecutive duplicates
        clean: list[tuple[float, float]] = []
        for p in pts:
            if not clean or math.hypot(p[0] - clean[-1][0], p[1] - clean[-1][1]) > 1e-9:
                clean.append(p)
        if len(clean) >= 2 and math.hypot(clean[0][0] - clean[-1][0], clean[0][1] - clean[-1][1]) <= 1e-9:
            clean.pop()
        if len(clean) < 3:
            return []
        if _ring_signed_area(clean) < 0:
            clean.reverse()
        ok_cvx, ccw_cvx = _is_convex_ccw(clean)
        if ok_cvx:
            return [ccw_cvx]
        if len(clean) > 64:
            # Safety guard for huge non-convex rings: keep convex hull fallback
            h = _convex_hull_ring(clean)
            return [h] if len(h) >= 3 else []
        tris: list[list[tuple[float, float]]] = []
        verts = list(clean)
        guard = len(verts) * len(verts) + 10
        while len(verts) > 3 and guard > 0:
            guard -= 1
            n = len(verts)
            clipped_ear = False
            for i in range(n):
                a = verts[(i - 1) % n]
                b = verts[i]
                c = verts[(i + 1) % n]
                if _orient(a[0], a[1], b[0], b[1], c[0], c[1]) <= 1e-10:
                    continue
                tri = [a, b, c]
                any_inside = False
                for j in range(n):
                    if j in ((i - 1) % n, i, (i + 1) % n):
                        continue
                    pj = verts[j]
                    if (
                        _orient(a[0], a[1], b[0], b[1], pj[0], pj[1]) >= -1e-9
                        and _orient(b[0], b[1], c[0], c[1], pj[0], pj[1]) >= -1e-9
                        and _orient(c[0], c[1], a[0], a[1], pj[0], pj[1]) >= -1e-9
                    ):
                        any_inside = True
                        break
                if not any_inside:
                    if abs(_ring_signed_area(tri)) > 1e-11:
                        tris.append(tri)
                    verts.pop(i)
                    clipped_ear = True
                    break
            if not clipped_ear:
                break
        if len(verts) == 3 and abs(_ring_signed_area(verts)) > 1e-11:
            tris.append(verts)
        return tris

    def _split_convex_by_convex(
        subj_ccw: list[tuple[float, float]],
        clip_ccw: list[tuple[float, float]],
    ) -> tuple[list[tuple[float, float]] | None, list[list[tuple[float, float]]]]:
        """Splits convex polygon subj_ccw by convex clip_ccw into (exact_inside, disjoint_outside_pieces)."""
        rem: list[tuple[float, float]] = list(subj_ccw)
        outside: list[list[tuple[float, float]]] = []
        m = len(clip_ccw)
        for i in range(m):
            cp1 = clip_ccw[i]
            cp2 = clip_ccw[(i + 1) % m]
            out_half = _clip_ring_halfplane(rem, cp1, cp2, keep_left=False)
            if out_half:
                outside.append(out_half)
            rem = _clip_ring_halfplane(rem, cp1, cp2, keep_left=True)
            if not rem:
                return None, [subj_ccw]
        return rem, outside

    def _flatten_polys(geom: BaseGeometry) -> list[Polygon]:
        if isinstance(geom, Polygon):
            return [] if geom.is_empty else [geom]
        if isinstance(geom, MultiPolygon):
            return [g for g in geom.geoms if not g.is_empty]
        return []

    def _wrap_polys(polys: list[Polygon]) -> BaseGeometry:
        valid = [p for p in polys if not p.is_empty and p.area > 1e-11]
        if not valid:
            return Polygon([])
        return valid[0] if len(valid) == 1 else MultiPolygon(valid)

    def _subtract_convex_list(
        pieces: list[list[tuple[float, float]]],
        clip_convex_list: list[list[tuple[float, float]]],
    ) -> list[list[tuple[float, float]]]:
        cur = list(pieces)
        for clip_c in clip_convex_list:
            if not cur:
                break
            nxt: list[list[tuple[float, float]]] = []
            c_xs = [p[0] for p in clip_c]
            c_ys = [p[1] for p in clip_c]
            cb = (min(c_xs), min(c_ys), max(c_xs), max(c_ys))
            for subj in cur:
                s_xs = [p[0] for p in subj]
                s_ys = [p[1] for p in subj]
                sb = (min(s_xs), min(s_ys), max(s_xs), max(s_ys))
                if not _bounds_intersect(sb, cb):
                    nxt.append(subj)
                    continue
                _ins, outs = _split_convex_by_convex(subj, clip_c)
                nxt.extend(outs)
            cur = nxt
        return cur

    def _polygon_to_convex_pieces(poly: Polygon) -> list[list[tuple[float, float]]]:
        if poly.is_empty:
            return []
        pieces = _ear_clip_ccw(poly.exterior.coords)
        for h in poly.interiors:
            if len(h.coords) >= 4:
                h_cvx = _ear_clip_ccw(h.coords)
                if h_cvx:
                    pieces = _subtract_convex_list(pieces, h_cvx)
        return pieces

    def _clip_segment_to_convex(
        p0: tuple[float, float],
        p1: tuple[float, float],
        clip_ccw: Sequence[tuple[float, float]],
    ) -> tuple[tuple[float, float], tuple[float, float]] | None:
        t0, t1 = 0.0, 1.0
        dx, dy = p1[0] - p0[0], p1[1] - p0[1]
        m = len(clip_ccw)
        for i in range(m):
            a = clip_ccw[i]
            b = clip_ccw[(i + 1) % m]
            # Inward normal for CCW edge a->b is (-(by-ay), bx-ax)
            nx = -(b[1] - a[1])
            ny = b[0] - a[0]
            num = nx * (p0[0] - a[0]) + ny * (p0[1] - a[1])
            den = -(nx * dx + ny * dy)
            if abs(den) < 1e-18:
                if num < -1e-9:
                    return None
                continue
            t = num / den
            if den < 0:
                if t > t1:
                    return None
                t0 = max(t0, t)
            else:
                if t < t0:
                    return None
                t1 = min(t1, t)
        if t0 > t1:
            return None
        return (
            (p0[0] + t0 * dx, p0[1] + t0 * dy),
            (p0[0] + t1 * dx, p0[1] + t1 * dy),
        )

    class _LinearRing:
        def __init__(self, coords: Sequence[tuple[float, float]]) -> None:
            pts = [_to_xy(c) for c in coords]
            if len(pts) >= 2 and math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) > _EPS:
                pts.append(pts[0])
            self.coords: list[tuple[float, float]] = pts

        @property
        def xy(self) -> tuple[list[float], list[float]]:
            return ([c[0] for c in self.coords], [c[1] for c in self.coords])

    class BaseGeometry:
        geom_type: str = "GeometryCollection"

        @property
        def is_empty(self) -> bool:
            return True

        @property
        def is_valid(self) -> bool:
            return True

        @property
        def area(self) -> float:
            return 0.0

        @property
        def length(self) -> float:
            return 0.0

        @property
        def bounds(self) -> tuple[float, float, float, float]:
            return (0.0, 0.0, 0.0, 0.0)

        @property
        def centroid(self) -> Point:
            b = self.bounds
            return Point(0.5 * (b[0] + b[2]), 0.5 * (b[1] + b[3]))

        def representative_point(self) -> Point:
            return self.centroid

        def buffer(self, dist: float) -> BaseGeometry:
            if self.is_empty:
                return self
            if dist == 0:
                return self
            minx, miny, maxx, maxy = self.bounds
            return box(minx - dist, miny - dist, maxx + dist, maxy + dist)

        def contains(self, other: BaseGeometry) -> bool:
            return False

        def intersects(self, other: BaseGeometry) -> bool:
            return False

        def distance(self, other: BaseGeometry) -> float:
            return float("inf")

        def intersection(self, other: BaseGeometry) -> BaseGeometry:
            return Polygon([])

        def union(self, other: BaseGeometry) -> BaseGeometry:
            return MultiPolygon([g for g in (self, other) if isinstance(g, Polygon) and not g.is_empty])

        def difference(self, other: BaseGeometry) -> BaseGeometry:
            return self

        def symmetric_difference(self, other: BaseGeometry) -> BaseGeometry:
            return self.difference(other).union(other.difference(self))

        @property
        def convex_hull(self) -> BaseGeometry:
            return self

    class Point(BaseGeometry):
        geom_type = "Point"

        def __init__(self, x: float = 0.0, y: float = 0.0) -> None:
            if isinstance(x, (tuple, list)):
                self.x = float(x[0])
                self.y = float(x[1])
            else:
                self.x = float(x)
                self.y = float(y)

        @property
        def coords(self) -> list[tuple[float, float]]:
            return [(self.x, self.y)]

        @property
        def is_empty(self) -> bool:
            return not (math.isfinite(self.x) and math.isfinite(self.y))

        @property
        def bounds(self) -> tuple[float, float, float, float]:
            return (self.x, self.y, self.x, self.y)

        @property
        def centroid(self) -> Point:
            return self

        def representative_point(self) -> Point:
            return self

        def distance(self, other: BaseGeometry) -> float:
            if isinstance(other, Point):
                return math.hypot(self.x - other.x, self.y - other.y)
            return other.distance(self)

        def intersects(self, other: BaseGeometry) -> bool:
            if isinstance(other, Point):
                return math.hypot(self.x - other.x, self.y - other.y) <= _EPS
            return other.intersects(self)

    class LineString(BaseGeometry):
        geom_type = "LineString"

        def __init__(self, coords: Sequence[Any] = ()) -> None:
            self.coords: list[tuple[float, float]] = [_to_xy(c) for c in coords]

        @property
        def is_empty(self) -> bool:
            return len(self.coords) < 2

        @property
        def xy(self) -> tuple[list[float], list[float]]:
            return ([c[0] for c in self.coords], [c[1] for c in self.coords])

        @property
        def length(self) -> float:
            return _ring_perimeter(self.coords)

        @property
        def bounds(self) -> tuple[float, float, float, float]:
            if not self.coords:
                return (0.0, 0.0, 0.0, 0.0)
            xs = [c[0] for c in self.coords]
            ys = [c[1] for c in self.coords]
            return (min(xs), min(ys), max(xs), max(ys))

        def representative_point(self) -> Point:
            if not self.coords:
                return Point(0.0, 0.0)
            mid = self.coords[len(self.coords) // 2]
            return Point(mid[0], mid[1])

        def interpolate(self, distance: float, normalized: bool = False) -> Point:
            if not self.coords:
                return Point(0.0, 0.0)
            if len(self.coords) == 1:
                return Point(self.coords[0][0], self.coords[0][1])
            tot = self.length
            target = (distance * tot) if normalized else float(distance)
            if target <= 0.0 or tot <= 1e-12:
                return Point(self.coords[0][0], self.coords[0][1])
            if target >= tot:
                return Point(self.coords[-1][0], self.coords[-1][1])
            acc = 0.0
            for i in range(len(self.coords) - 1):
                x0, y0 = self.coords[i]
                x1, y1 = self.coords[i + 1]
                sl = math.hypot(x1 - x0, y1 - y0)
                if acc + sl >= target and sl > 1e-12:
                    t = (target - acc) / sl
                    return Point(x0 + t * (x1 - x0), y0 + t * (y1 - y0))
                acc += sl
            return Point(self.coords[-1][0], self.coords[-1][1])

        @property
        def convex_hull(self) -> BaseGeometry:
            h = _convex_hull_ring(self.coords)
            if len(h) >= 3:
                return Polygon(h)
            if len(h) == 2:
                return LineString(h)
            return Point(h[0][0], h[0][1]) if h else Polygon([])

        def distance(self, other: BaseGeometry) -> float:
            if self.is_empty or other.is_empty:
                return float("inf")
            if isinstance(other, Point):
                best = float("inf")
                for i in range(len(self.coords) - 1):
                    a, b = self.coords[i], self.coords[i + 1]
                    d = _point_to_seg_dist(other.x, other.y, a[0], a[1], b[0], b[1])
                    best = min(best, d)
                return best
            if isinstance(other, LineString):
                if self.intersects(other):
                    return 0.0
                best = float("inf")
                for pt in self.coords:
                    best = min(best, other.distance(Point(pt[0], pt[1])))
                for pt in other.coords:
                    best = min(best, self.distance(Point(pt[0], pt[1])))
                return best
            return other.distance(self)

        def intersects(self, other: BaseGeometry) -> bool:
            if self.is_empty or other.is_empty:
                return False
            if not _bounds_intersect(self.bounds, other.bounds):
                return False
            if isinstance(other, Point):
                return self.distance(other) <= _EPS
            if isinstance(other, LineString):
                for i in range(len(self.coords) - 1):
                    a, b = self.coords[i], self.coords[i + 1]
                    for j in range(len(other.coords) - 1):
                        if _segs_intersect(a, b, other.coords[j], other.coords[j + 1]):
                            return True
                return False
            return other.intersects(self)

        def intersection(self, other: BaseGeometry) -> BaseGeometry:
            if self.is_empty or other.is_empty or not _bounds_intersect(self.bounds, other.bounds):
                return LineString([])
            if isinstance(other, Polygon):
                ok_convex, ccw = _is_convex_ccw(other.exterior.coords)
                if not ok_convex:
                    bx0, by0, bx1, by1 = other.bounds
                    ccw = [(bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)]
                clipped_segs: list[LineString] = []
                for i in range(len(self.coords) - 1):
                    res = _clip_segment_to_convex(self.coords[i], self.coords[i + 1], ccw)
                    if res is not None and math.hypot(res[1][0] - res[0][0], res[1][1] - res[0][1]) > _EPS:
                        clipped_segs.append(LineString([res[0], res[1]]))
                if not clipped_segs:
                    return LineString([])
                if len(clipped_segs) == 1:
                    return clipped_segs[0]
                return MultiLineString(clipped_segs)
            if isinstance(other, MultiPolygon):
                parts: list[LineString] = []
                for p in other.geoms:
                    sub = self.intersection(p)
                    if isinstance(sub, LineString) and not sub.is_empty:
                        parts.append(sub)
                    elif isinstance(sub, MultiLineString):
                        parts.extend(sub.geoms)
                if not parts:
                    return LineString([])
                return parts[0] if len(parts) == 1 else MultiLineString(parts)
            return LineString([])

    class MultiLineString(BaseGeometry):
        geom_type = "MultiLineString"

        def __init__(self, geoms: Sequence[LineString] = ()) -> None:
            self.geoms: list[LineString] = [g for g in geoms if isinstance(g, LineString) and not g.is_empty]

        @property
        def is_empty(self) -> bool:
            return not self.geoms

        @property
        def length(self) -> float:
            return sum(g.length for g in self.geoms)

        @property
        def bounds(self) -> tuple[float, float, float, float]:
            if not self.geoms:
                return (0.0, 0.0, 0.0, 0.0)
            bs = [g.bounds for g in self.geoms]
            return (min(b[0] for b in bs), min(b[1] for b in bs), max(b[2] for b in bs), max(b[3] for b in bs))

        def distance(self, other: BaseGeometry) -> float:
            if not self.geoms:
                return float("inf")
            return min(g.distance(other) for g in self.geoms)

        def intersects(self, other: BaseGeometry) -> bool:
            return any(g.intersects(other) for g in self.geoms)

        def intersection(self, other: BaseGeometry) -> BaseGeometry:
            out: list[LineString] = []
            for g in self.geoms:
                sub = g.intersection(other)
                if isinstance(sub, LineString) and not sub.is_empty:
                    out.append(sub)
                elif isinstance(sub, MultiLineString):
                    out.extend(sub.geoms)
            return MultiLineString(out)

    class Polygon(BaseGeometry):
        geom_type = "Polygon"

        def __init__(
            self,
            shell: Sequence[Any] = (),
            holes: Sequence[Sequence[Any]] | None = None,
        ) -> None:
            pts = [_to_xy(c) for c in shell]
            if len(pts) < 3:
                self.exterior = _LinearRing([])
                self.interiors: list[_LinearRing] = []
            else:
                self.exterior = _LinearRing(pts)
                self.interiors = [_LinearRing([_to_xy(c) for c in h]) for h in (holes or []) if len(h) >= 3]

        @property
        def is_empty(self) -> bool:
            return len(self.exterior.coords) < 4 or self.area <= 1e-12

        @property
        def area(self) -> float:
            if len(self.exterior.coords) < 4:
                return 0.0
            ext_a = abs(_ring_signed_area(self.exterior.coords[:-1]))
            holes_a = sum(abs(_ring_signed_area(h.coords[:-1])) for h in self.interiors if len(h.coords) >= 4)
            return max(0.0, ext_a - holes_a)

        @property
        def length(self) -> float:
            total = _ring_perimeter(self.exterior.coords)
            for h in self.interiors:
                total += _ring_perimeter(h.coords)
            return total

        @property
        def bounds(self) -> tuple[float, float, float, float]:
            if not self.exterior.coords:
                return (0.0, 0.0, 0.0, 0.0)
            xs = [c[0] for c in self.exterior.coords]
            ys = [c[1] for c in self.exterior.coords]
            return (min(xs), min(ys), max(xs), max(ys))

        @property
        def centroid(self) -> Point:
            pts = self.exterior.coords[:-1]
            if len(pts) < 3:
                return Point(0.0, 0.0)
            a2 = 0.0
            cx = 0.0
            cy = 0.0
            n = len(pts)
            for i in range(n):
                x0, y0 = pts[i]
                x1, y1 = pts[(i + 1) % n]
                cross = x0 * y1 - x1 * y0
                a2 += cross
                cx += (x0 + x1) * cross
                cy += (y0 + y1) * cross
            if abs(a2) < 1e-12:
                b = self.bounds
                return Point(0.5 * (b[0] + b[2]), 0.5 * (b[1] + b[3]))
            return Point(cx / (3.0 * a2), cy / (3.0 * a2))

        def representative_point(self) -> Point:
            c = self.centroid
            if self.contains(c):
                return c
            if self.exterior.coords:
                # Fallback: midpoint of first interior-safe chord or average of first 3 vertices
                pts = self.exterior.coords[:-1]
                for i in range(len(pts)):
                    p0, p1 = pts[i], pts[(i + 2) % len(pts)]
                    cand = Point(0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1]))
                    if self.contains(cand):
                        return cand
            return c

        def contains(self, other: BaseGeometry) -> bool:
            if self.is_empty or other.is_empty:
                return False
            if isinstance(other, Point):
                if not _bounds_intersect(self.bounds, other.bounds):
                    return False
                if not _point_in_ring(other.x, other.y, self.exterior.coords[:-1]):
                    return False
                return all(not _point_in_ring(other.x, other.y, h.coords[:-1]) for h in self.interiors)
            sb = self.bounds
            ob = other.bounds
            if ob[0] < sb[0] - _EPS or ob[1] < sb[1] - _EPS or ob[2] > sb[2] + _EPS or ob[3] > sb[3] + _EPS:
                return False
            if isinstance(other, LineString):
                ext_ls = LineString(self.exterior.coords)
                for px, py in other.coords:
                    pt = Point(px, py)
                    if not (self.contains(pt) or ext_ls.distance(pt) <= _EPS):
                        return False
                # Verify segment midpoints lie inside (rejects chords crossing concavities or holes)
                coords = other.coords
                for k in range(len(coords) - 1):
                    mp = Point(0.5 * (coords[k][0] + coords[k + 1][0]), 0.5 * (coords[k][1] + coords[k + 1][1]))
                    if not (self.contains(mp) or ext_ls.distance(mp) <= _EPS):
                        return False
                return not any(
                    LineString(h.coords).intersects(other) and not self.contains(other.interpolate(0.5, normalized=True))
                    for h in self.interiors
                )
            if isinstance(other, Polygon):
                if not self.contains(other.representative_point()):
                    return False
                ext_ls = LineString(self.exterior.coords)
                o_pts = other.exterior.coords[:-1]
                for px, py in o_pts:
                    pt = Point(px, py)
                    if not (self.contains(pt) or ext_ls.distance(pt) <= _EPS):
                        return False
                # Ensure no exterior chord of other escapes a concavity or enters an interior hole of self
                n_o = len(o_pts)
                for k in range(n_o):
                    p0, p1 = o_pts[k], o_pts[(k + 1) % n_o]
                    mp = Point(0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1]))
                    if not (self.contains(mp) or ext_ls.distance(mp) <= _EPS):
                        return False
                for h in self.interiors:
                    if h.coords and other.contains(Point(h.coords[0][0], h.coords[0][1])):
                        return False
                return True
            return False

        def distance(self, other: BaseGeometry) -> float:
            if self.is_empty or other.is_empty:
                return float("inf")
            if isinstance(other, Point):
                if self.contains(other):
                    return 0.0
                return LineString(self.exterior.coords).distance(other)
            if self.intersects(other):
                return 0.0
            return LineString(self.exterior.coords).distance(other)

        def intersects(self, other: BaseGeometry) -> bool:
            if self.is_empty or other.is_empty:
                return False
            if not _bounds_intersect(self.bounds, other.bounds):
                return False
            if isinstance(other, Point):
                return self.contains(other) or LineString(self.exterior.coords).distance(other) <= _EPS
            if isinstance(other, LineString):
                if any(self.contains(Point(p[0], p[1])) for p in other.coords):
                    return True
                return LineString(self.exterior.coords).intersects(other)
            if isinstance(other, MultiLineString):
                return any(self.intersects(g) for g in other.geoms)
            if isinstance(other, Polygon):
                if self.contains(other.representative_point()) or other.contains(self.representative_point()):
                    return True
                if any(self.contains(Point(p[0], p[1])) for p in other.exterior.coords):
                    return True
                if any(other.contains(Point(p[0], p[1])) for p in self.exterior.coords):
                    return True
                return LineString(self.exterior.coords).intersects(LineString(other.exterior.coords))
            if isinstance(other, MultiPolygon):
                return any(self.intersects(g) for g in other.geoms)
            return False

        @property
        def convex_hull(self) -> BaseGeometry:
            if not self.exterior.coords:
                return Polygon([])
            h = _convex_hull_ring(self.exterior.coords[:-1])
            if len(h) >= 3:
                return Polygon(h)
            if len(h) == 2:
                return LineString(h)
            return Point(h[0][0], h[0][1]) if h else Polygon([])

        def intersection(self, other: BaseGeometry) -> BaseGeometry:
            if self.is_empty or other.is_empty or not _bounds_intersect(self.bounds, other.bounds):
                return Polygon([])
            if isinstance(other, LineString):
                return other.intersection(self)
            if isinstance(other, Polygon):
                p_a = _polygon_to_convex_pieces(self)
                p_b = _polygon_to_convex_pieces(other)
                out_polys: list[Polygon] = []
                for ca in p_a:
                    for cb in p_b:
                        clipped = _clip_polygon_sutherland_hodgman(ca, cb)
                        if len(clipped) >= 3 and abs(_ring_signed_area(clipped)) > 1e-11:
                            out_polys.append(Polygon(clipped))
                return _wrap_polys(out_polys)
            if isinstance(other, MultiPolygon):
                out_polys_m: list[Polygon] = []
                for g in other.geoms:
                    out_polys_m.extend(_flatten_polys(self.intersection(g)))
                return _wrap_polys(out_polys_m)
            return Polygon([])

        def difference(self, other: BaseGeometry) -> BaseGeometry:
            if self.is_empty or other.is_empty or not _bounds_intersect(self.bounds, other.bounds):
                return self
            if isinstance(other, Polygon):
                # Clean hole fast-path: if other has no holes and lies strictly inside self without crossing boundaries,
                # store as a clean interior ring so exterior/interiors topology is preserved!
                if (
                    not other.interiors
                    and self.contains(other.representative_point())
                    and not LineString(self.exterior.coords).intersects(LineString(other.exterior.coords))
                    and all(
                        self.contains(Point(px, py)) for px, py in other.exterior.coords[:-1]
                    )
                    and all(
                        not LineString(h.coords).intersects(LineString(other.exterior.coords))
                        and not other.contains(Point(h.coords[0][0], h.coords[0][1]))
                        for h in self.interiors
                    )
                ):
                    new_holes = [h.coords[:-1] for h in self.interiors] + [other.exterior.coords[:-1]]
                    return Polygon(self.exterior.coords[:-1], holes=new_holes)
                p_a = _polygon_to_convex_pieces(self)
                p_b = _polygon_to_convex_pieces(other)
                rem = _subtract_convex_list(p_a, p_b)
                return _wrap_polys([Polygon(r) for r in rem])
            if isinstance(other, MultiPolygon):
                cur: BaseGeometry = self
                for g in other.geoms:
                    cur = cur.difference(g)
                    if cur.is_empty:
                        break
                return cur
            return self

        def union(self, other: BaseGeometry) -> BaseGeometry:
            if self.is_empty:
                return other
            if other.is_empty:
                return self
            other_polys = _flatten_polys(other)
            if not other_polys:
                return self
            if not self.intersects(other):
                return _wrap_polys([self] + other_polys)
            rem_self = _flatten_polys(self.difference(other))
            return _wrap_polys(other_polys + rem_self)

        def symmetric_difference(self, other: BaseGeometry) -> BaseGeometry:
            if self.is_empty:
                return other
            if other.is_empty:
                return self
            if not self.intersects(other):
                return _wrap_polys([self] + _flatten_polys(other))
            d1 = _flatten_polys(self.difference(other))
            d2 = _flatten_polys(other.difference(self))
            return _wrap_polys(d1 + d2)

    class MultiPolygon(BaseGeometry):
        geom_type = "MultiPolygon"

        def __init__(self, geoms: Sequence[Polygon] = ()) -> None:
            self.geoms: list[Polygon] = [g for g in geoms if isinstance(g, Polygon) and not g.is_empty]

        @property
        def is_empty(self) -> bool:
            return not self.geoms

        @property
        def area(self) -> float:
            return sum(g.area for g in self.geoms)

        @property
        def length(self) -> float:
            return sum(g.length for g in self.geoms)

        @property
        def bounds(self) -> tuple[float, float, float, float]:
            if not self.geoms:
                return (0.0, 0.0, 0.0, 0.0)
            bs = [g.bounds for g in self.geoms]
            return (min(b[0] for b in bs), min(b[1] for b in bs), max(b[2] for b in bs), max(b[3] for b in bs))

        def representative_point(self) -> Point:
            if not self.geoms:
                return Point(0.0, 0.0)
            return max(self.geoms, key=lambda g: g.area).representative_point()

        def contains(self, other: BaseGeometry) -> bool:
            return any(g.contains(other) for g in self.geoms)

        def intersects(self, other: BaseGeometry) -> bool:
            return any(g.intersects(other) for g in self.geoms)

        def distance(self, other: BaseGeometry) -> float:
            if not self.geoms:
                return float("inf")
            return min(g.distance(other) for g in self.geoms)

        def intersection(self, other: BaseGeometry) -> BaseGeometry:
            polys: list[Polygon] = []
            for g in self.geoms:
                sub = g.intersection(other)
                if isinstance(sub, Polygon) and not sub.is_empty:
                    polys.append(sub)
                elif isinstance(sub, MultiPolygon):
                    polys.extend(sub.geoms)
            if not polys:
                return Polygon([])
            return polys[0] if len(polys) == 1 else MultiPolygon(polys)

        @property
        def convex_hull(self) -> BaseGeometry:
            pts = [pt for g in self.geoms for pt in g.exterior.coords[:-1]]
            h = _convex_hull_ring(pts)
            return Polygon(h) if len(h) >= 3 else Polygon([])

        def difference(self, other: BaseGeometry) -> BaseGeometry:
            out: list[Polygon] = []
            for g in self.geoms:
                out.extend(_flatten_polys(g.difference(other)))
            return _wrap_polys(out)

        def union(self, other: BaseGeometry) -> BaseGeometry:
            if other.is_empty:
                return self
            if not self.geoms:
                return other
            other_polys = _flatten_polys(other)
            if not other_polys:
                return self
            if not self.intersects(other):
                return _wrap_polys(list(self.geoms) + other_polys)
            rem_self = _flatten_polys(self.difference(other))
            return _wrap_polys(other_polys + rem_self)

        def symmetric_difference(self, other: BaseGeometry) -> BaseGeometry:
            d1 = _flatten_polys(self.difference(other))
            d2 = _flatten_polys(other.difference(self))
            return _wrap_polys(d1 + d2)

    def unary_union(geoms: Iterable[BaseGeometry]) -> BaseGeometry:
        acc: BaseGeometry | None = None
        for g in geoms:
            if g is None or g.is_empty:
                continue
            acc = g if acc is None else acc.union(g)
        return acc if acc is not None else Polygon([])

    def box(minx: float, miny: float, maxx: float, maxy: float) -> Polygon:
        return Polygon([(minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy)])

    class STRtree:
        """Pure-Python bounding-box spatial index compatible with Shapely 2.x STRtree.query()."""

        def __init__(self, geoms: Iterable[BaseGeometry]) -> None:
            self._bounds: list[tuple[float, float, float, float]] = [
                g.bounds if g is not None and not g.is_empty else (float("inf"), float("inf"), float("-inf"), float("-inf"))
                for g in geoms
            ]

        def query(self, geom: BaseGeometry) -> list[int]:
            if geom is None or geom.is_empty:
                return []
            qx0, qy0, qx1, qy1 = geom.bounds
            hits: list[int] = []
            for idx, (bx0, by0, bx1, by1) in enumerate(self._bounds):
                if bx1 >= qx0 - _EPS and bx0 <= qx1 + _EPS and by1 >= qy0 - _EPS and by0 <= qy1 + _EPS:
                    hits.append(idx)
            return hits


__all__ = [
    "HAS_SHAPELY",
    "BaseGeometry",
    "LineString",
    "MultiLineString",
    "MultiPolygon",
    "Point",
    "Polygon",
    "STRtree",
    "box",
    "unary_union",
]
