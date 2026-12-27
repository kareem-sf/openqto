"""High-speed pure-Python ISO 32000-1 PDF vector, OCG, style, clipping, and XObject interpreter.

Built directly on pypdf (BSD-3-Clause) without using pypdf's token-capped ContentStream AST so 28 MB / 1.5M-op
AutoCAD PDFs parse cleanly in seconds with real W/W* clipping, recursive Form XObjects, OCG layer tracking,
style-signature clustering for flattened PDFs, exact Bezier flattening, and UserUnit/CropBox/Rotate normalization.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject

from ._geom_compat import LineString, Polygon, box
from .geometry_ops import ExtractedGeomItem, assemble_compound_polygon

PT_TO_MM = 25.4 / 72.0

# Compiled bytes tokenizer skipping literal strings (...) and comments %... cleanly
_PDF_TOKEN_RE = re.compile(
    rb"%[^\r\n]*"
    rb"|\((?:\\.|[^\\()])*\)"
    rb"|<[0-9A-Fa-f\s]*>"
    rb"|<<|>>|\[|\]"
    rb"|/[^\s\[\]<>(){}/%]+"
    rb"|[+-]?(?:\d+\.?\d*|\.\d+)"
    rb"|[A-Za-z*'\"]+"
)

# Graphics operators we actively track (anything else simply clears the operand stack)
_PATH_BUILD_OPS = frozenset({b"m", b"l", b"c", b"v", b"y", b"h", b"re"})
_PATH_PAINT_OPS = frozenset({b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"n"})
_CLIP_OPS = frozenset({b"W", b"W*"})


@dataclass
class PDFImagePlacement:
    name: str
    page_index: int
    bbox_mm: tuple[float, float, float, float]
    pixel_width: int
    pixel_height: int
    dpi_x: float
    dpi_y: float
    area_ratio: float


@dataclass
class PDFClipViewport:
    bbox_mm: tuple[float, float, float, float]
    area_ratio: float
    primitive_count: int = 0


@dataclass
class PDFPageVectorData:
    page_index: int
    paper_width_mm: float
    paper_height_mm: float
    user_unit: float
    rotate_deg: int
    media_box_pt: list[float]
    crop_box_pt: list[float]
    has_ocg_layers: bool
    ocg_names: list[str]
    off_ocg_names: set[str]
    items: list[ExtractedGeomItem] = field(default_factory=list)
    images: list[PDFImagePlacement] = field(default_factory=list)
    clip_viewports: list[PDFClipViewport] = field(default_factory=list)
    raw_path_op_count: int = 0
    raw_text_op_count: int = 0
    micro_glyph_stroke_count: int = 0
    clipped_out_count: int = 0
    truncated_count: int = 0
    form_xobject_count: int = 0
    style_signatures: dict[str, str] = field(default_factory=dict)


@dataclass
class _GState:
    ctm: tuple[float, float, float, float, float, float] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    line_width: float = 1.0
    dash: tuple[int, ...] = ()
    stroke_rgb: tuple[float, float, float] = (0.0, 0.0, 0.0)
    fill_rgb: tuple[float, float, float] = (0.0, 0.0, 0.0)
    fill_alpha: float = 1.0
    stroke_alpha: float = 1.0
    clip_box_mm: tuple[float, float, float, float] = (0.0, 0.0, 1e9, 1e9)
    clip_poly_mm: Polygon | None = None
    clip_empty: bool = False

    def copy(self) -> _GState:
        return _GState(
            ctm=self.ctm,
            line_width=self.line_width,
            dash=self.dash,
            stroke_rgb=self.stroke_rgb,
            fill_rgb=self.fill_rgb,
            fill_alpha=self.fill_alpha,
            stroke_alpha=self.stroke_alpha,
            clip_box_mm=self.clip_box_mm,
            clip_poly_mm=self.clip_poly_mm,
            clip_empty=self.clip_empty,
        )


def _mul_ctm(
    m1: tuple[float, float, float, float, float, float],
    m2: tuple[float, float, float, float, float, float],
) -> tuple[float, float, float, float, float, float]:
    """Computes PDF CTM concatenation m1 * m2 where point transforms as [x y 1] * M."""
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        e1 * a2 + f1 * c2 + e2,
        e1 * b2 + f1 * d2 + f2,
    )


def _apply_ctm(m: tuple[float, float, float, float, float, float], x: float, y: float) -> tuple[float, float]:
    return (m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])


def _ctm_scale(m: tuple[float, float, float, float, float, float]) -> float:
    det = abs(m[0] * m[3] - m[1] * m[2])
    return math.sqrt(det) if det > 1e-18 else 1.0


def build_page_to_upright_mm_matrix(
    crop_box_pt: tuple[float, float, float, float],
    user_unit: float,
    rotate_deg: int,
) -> tuple[tuple[float, float, float, float, float, float], float, float]:
    """Returns affine matrix mapping raw PDF user coordinates to upright CropBox-relative paper millimeters."""
    cx0, cy0, cx1, cy1 = crop_box_pt
    s = user_unit * PT_TO_MM
    w_mm = max(1e-3, (cx1 - cx0) * s)
    h_mm = max(1e-3, (cy1 - cy0) * s)
    rot = int(rotate_deg) % 360

    # First translate (-cx0, -cy0) and scale by s: u = s*x - s*cx0, v = s*y - s*cy0
    m_base = (s, 0.0, 0.0, s, -cx0 * s, -cy0 * s)
    if rot == 90:
        # Clockwise 90: (x', y') = (v, W - u)
        m_rot = (0.0, -1.0, 1.0, 0.0, 0.0, w_mm)
        return _mul_ctm(m_base, m_rot), h_mm, w_mm
    if rot == 180:
        m_rot = (-1.0, 0.0, 0.0, -1.0, w_mm, h_mm)
        return _mul_ctm(m_base, m_rot), w_mm, h_mm
    if rot == 270:
        # Clockwise 270 (CCW 90): (x', y') = (H - v, u)
        m_rot = (0.0, 1.0, -1.0, 0.0, h_mm, 0.0)
        return _mul_ctm(m_base, m_rot), h_mm, w_mm
    return m_base, w_mm, h_mm


def _clip_segment_liang_barsky(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    cbox: tuple[float, float, float, float],
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    """Fast exact Liang-Barsky line segment clipping against axis-aligned rectangle cbox."""
    xmin, ymin, xmax, ymax = cbox
    dx = x1 - x0
    dy = y1 - y0
    t0, t1 = 0.0, 1.0
    for p, q in (
        (-dx, x0 - xmin),
        (dx, xmax - x0),
        (-dy, y0 - ymin),
        (dy, ymax - y0),
    ):
        if abs(p) <= 1e-12:
            if q < -1e-9:
                return None
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return None
                t0 = max(t0, r)
            else:
                if r < t0:
                    return None
                t1 = min(t1, r)
    if t1 < t0:
        return None
    return (x0 + t0 * dx, y0 + t0 * dy), (x0 + t1 * dx, y0 + t1 * dy)


def _flatten_cubic_bezier(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    max_sagitta_mm: float = 0.04,
) -> list[tuple[float, float]]:
    """Adaptive recursive De Casteljau cubic Bezier flattening bounded by max_sagitta_mm."""
    out: list[tuple[float, float]] = []
    stack: list[tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float], int]] = [
        (p0, p1, p2, p3, 0)
    ]
    tol_sq = max(1e-8, max_sagitta_mm * max_sagitta_mm)

    while stack:
        a, b, c, d, depth = stack.pop()
        if depth >= 6:
            out.append(d)
            continue
        # Division-free cubic flatness test (handles closed teardrop Beziers p0==p3 and collinear control overshoots!)
        ux = 3.0 * b[0] - 2.0 * a[0] - d[0]
        uy = 3.0 * b[1] - 2.0 * a[1] - d[1]
        vx = 3.0 * c[0] - a[0] - 2.0 * d[0]
        vy = 3.0 * c[1] - a[1] - 2.0 * d[1]
        if max(ux * ux + uy * uy, vx * vx + vy * vy) <= 16.0 * tol_sq:
            out.append(d)
            continue
        ab = ((a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5)
        bc = ((b[0] + c[0]) * 0.5, (b[1] + c[1]) * 0.5)
        cd = ((c[0] + d[0]) * 0.5, (c[1] + d[1]) * 0.5)
        abc = ((ab[0] + bc[0]) * 0.5, (ab[1] + bc[1]) * 0.5)
        bcd = ((bc[0] + cd[0]) * 0.5, (bc[1] + cd[1]) * 0.5)
        mid = ((abc[0] + bcd[0]) * 0.5, (abc[1] + bcd[1]) * 0.5)
        stack.append((mid, bcd, cd, d, depth + 1))
        stack.append((a, ab, abc, mid, depth + 1))
    return out


def _quantize_color_name(rgb: tuple[float, float, float]) -> str:
    r, g, b = (max(0.0, min(1.0, float(v))) for v in rgb)
    mx = max(r, g, b)
    mn = min(r, g, b)
    sat = (mx - mn) / mx if mx > 1e-4 else 0.0
    if mx < 0.22:
        return "BLACK"
    if mn > 0.88:
        return "WHITE"
    if sat < 0.18:
        return "DARKGRAY" if mx < 0.55 else "GRAY"
    if r >= g and r >= b:
        if g > 0.55 and b < 0.35:
            return "AMBER"
        if b > 0.50:
            return "MAGENTA"
        return "RED"
    if g >= r and g >= b:
        if b > 0.50:
            return "CYAN"
        return "GREEN"
    if r > 0.40:
        return "PURPLE"
    return "BLUE"


def _quantize_lw_mm(lw_mm: float) -> str:
    bins = (0.10, 0.15, 0.20, 0.25, 0.35, 0.50, 0.70, 1.00)
    best = min(bins, key=lambda b: abs(lw_mm - b))
    return f"{best:.2f}mm"


def _make_style_layer_name(
    is_fill: bool,
    stroke_rgb: tuple[float, float, float],
    fill_rgb: tuple[float, float, float],
    lw_mm: float,
    dash: tuple[int, ...],
) -> tuple[str, str]:
    if is_fill:
        cname = _quantize_color_name(fill_rgb)
        name = f"STYLE_{cname}_FILLED"
        sig = f"fill={cname}"
        return name, sig
    cname = _quantize_color_name(stroke_rgb)
    lw_tag = _quantize_lw_mm(lw_mm)
    dash_tag = "DASHED" if dash else "SOLID"
    name = f"STYLE_{cname}_LW{lw_tag}_{dash_tag}"
    sig = f"stroke={cname},lw={lw_tag},dash={dash_tag}"
    return name, sig


def _extract_root_ocgs(reader: PdfReader) -> tuple[list[str], set[str]]:
    ocg_names: list[str] = []
    off_names: set[str] = set()
    try:
        root = reader.trailer["/Root"].get_object()
        oc_props = root.get("/OCProperties")
        if not oc_props:
            return [], set()
        oc_obj = oc_props.get_object()
        for ref in oc_obj.get("/OCGs", []):
            g = ref.get_object()
            nm = str(g.get("/Name", "")).strip()
            if nm and nm not in ocg_names:
                ocg_names.append(nm)
        default_d = oc_obj.get("/D")
        if default_d:
            d_obj = default_d.get_object()
            for ref in d_obj.get("/OFF", []):
                g = ref.get_object()
                nm = str(g.get("/Name", "")).strip()
                if nm:
                    off_names.add(nm)
    except Exception:
        pass
    return ocg_names, off_names


def _resolve_props_ocg_map(resources: Any) -> dict[bytes, str]:
    mapping: dict[bytes, str] = {}
    if not resources:
        return mapping
    try:
        res_obj = resources.get_object() if isinstance(resources, IndirectObject) else resources
        props = res_obj.get("/Properties")
        if not props:
            return mapping
        props_obj = props.get_object()
        for key, val in props_obj.items():
            target = val.get_object()
            if not isinstance(target, DictionaryObject):
                continue
            ttype = str(target.get("/Type", ""))
            if ttype == "/OCG":
                nm = str(target.get("/Name", "")).strip()
                if nm:
                    mapping[str(key).encode("latin-1", errors="ignore")] = nm
            elif ttype == "/OCMD":
                ocgs = target.get("/OCGs")
                if ocgs is not None:
                    ocgs_obj = ocgs.get_object()
                    if isinstance(ocgs_obj, DictionaryObject):
                        nm = str(ocgs_obj.get("/Name", "")).strip()
                        if nm:
                            mapping[str(key).encode("latin-1", errors="ignore")] = nm
                    elif isinstance(ocgs_obj, ArrayObject) and len(ocgs_obj) > 0:
                        nm = str(ocgs_obj[0].get_object().get("/Name", "")).strip()
                        if nm:
                            mapping[str(key).encode("latin-1", errors="ignore")] = nm
    except Exception:
        pass
    return mapping


def _get_stream_bytes(contents_obj: Any) -> bytes:
    if contents_obj is None:
        return b""
    obj = contents_obj.get_object() if isinstance(contents_obj, IndirectObject) else contents_obj
    if isinstance(obj, ArrayObject):
        parts: list[bytes] = []
        for item in obj:
            try:
                parts.append(item.get_object().get_data())
            except Exception:
                continue
        return b"\n".join(parts)
    try:
        return obj.get_data()
    except Exception:
        return b""


def _parse_float(tok: bytes) -> float | None:
    try:
        return float(tok)
    except ValueError:
        return None


def parse_pdf_page_vectors(
    reader: PdfReader,
    page_index_1based: int,
    *,
    x_offset_mm: float = 0.0,
    max_items_per_page: int = 85000,
) -> PDFPageVectorData:
    """Streams a single PDF page (including Form XObjects, OCGs, and real W/W* clipping) into ExtractedGeomItems."""
    page = reader.pages[page_index_1based - 1]
    mb = [float(x) for x in page.mediabox]
    cb = [float(x) for x in page.cropbox]
    user_unit = float(page.get("/UserUnit", 1.0) or 1.0)
    rotate_deg = int(page.get("/Rotate", 0) or 0)

    page_to_mm, paper_w_mm, paper_h_mm = build_page_to_upright_mm_matrix(
        (cb[0], cb[1], cb[2], cb[3]),
        user_unit=user_unit,
        rotate_deg=rotate_deg,
    )
    page_area_mm2 = max(1e-3, paper_w_mm * paper_h_mm)
    root_ocgs, off_ocgs = _extract_root_ocgs(reader)

    data = PDFPageVectorData(
        page_index=page_index_1based,
        paper_width_mm=round(paper_w_mm, 4),
        paper_height_mm=round(paper_h_mm, 4),
        user_unit=user_unit,
        rotate_deg=rotate_deg,
        media_box_pt=mb,
        crop_box_pt=cb,
        has_ocg_layers=len(root_ocgs) > 0,
        ocg_names=list(root_ocgs),
        off_ocg_names=set(off_ocgs),
    )

    seen_ocgs_in_stream: set[str] = set()
    clip_vp_map: dict[tuple[int, int, int, int], PDFClipViewport] = {}
    handle_seq = 0
    visited_forms: set[int] = set()
    # Heavy CAD streams (>2MB raw) drop sub-0.18mm micro-ticks/glyph strokes during streaming for <=10s latency
    heavy_mode = False
    glyph_cand_indices: list[tuple[int, bool]] = []

    def _next_handle(prefix: str = "P") -> str:
        nonlocal handle_seq
        handle_seq += 1
        return f"{prefix}{page_index_1based}_{handle_seq}"

    def _emit_subpaths(
        subpaths: list[tuple[list[tuple[float, float]], bool]],
        op: bytes,
        gs: _GState,
        active_ocg: str | None,
    ) -> None:
        if not subpaths:
            return
        is_stroke = op in (b"S", b"s", b"B", b"B*", b"b", b"b*")
        is_fill = op in (b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*")
        force_close = op in (b"s", b"b", b"b*", b"f", b"F", b"f*", b"B", b"B*")

        # Skip invisible white fills covering whole page background
        if is_fill and not is_stroke and _quantize_color_name(gs.fill_rgb) == "WHITE":
            return

        cbox = gs.clip_box_mm
        scale_mm = _ctm_scale(gs.ctm)
        lw_mm = gs.line_width * scale_mm
        has_active_ocg = bool(active_ocg)
        if active_ocg:
            seen_ocgs_in_stream.add(active_ocg)

        # Register viewport primitive hits if current clip box matches a tracked viewport
        if gs.clip_empty:
            data.clipped_out_count += len(subpaths)
            return
        if is_fill and not is_stroke and gs.fill_alpha <= 0.01:
            return
        if is_stroke and not is_fill and gs.stroke_alpha <= 0.01:
            return

        vp_key = (round(cbox[0]), round(cbox[1]), round(cbox[2]), round(cbox[3]))
        if vp_key in clip_vp_map:
            clip_vp_map[vp_key].primitive_count += len(subpaths)

        # Compound PDF filled path hole assembly (ISO 32000-1 f/f*/B/B*):
        # Resolve outer shells minus interior cutouts (stairwells, shafts, hollow walls) BEFORE emitting
        # so cutouts are subtracted instead of added (+2*A_hole bug)!
        if is_fill and len(subpaths) >= 2:
            raw_rings: list[Polygon] = []
            all_tiny_glyphs = True
            for rpts, _cf in subpaths:
                if len(rpts) < 3:
                    continue
                xs_r = [p[0] for p in rpts]
                ys_r = [p[1] for p in rpts]
                if max(xs_r) - min(xs_r) > 4.5 or max(ys_r) - min(ys_r) > 4.5:
                    all_tiny_glyphs = False
                rg = list(rpts)
                if math.hypot(rg[-1][0] - rg[0][0], rg[-1][1] - rg[0][1]) > 1e-5:
                    rg.append(rg[0])
                if len(rg) >= 4:
                    try:
                        rp = Polygon(rg)
                        if not rp.is_valid:
                            rp = rp.buffer(0)
                        if rp.geom_type == "Polygon" and rp.area > 1e-6:
                            raw_rings.append(rp)
                    except Exception:
                        continue
            if len(raw_rings) >= 2 and not all_tiny_glyphs:
                if len(data.items) >= max_items_per_page:
                    data.truncated_count += len(raw_rings)
                    return
                assembled = assemble_compound_polygon(raw_rings, even_odd=(op in (b"f*", b"B*", b"b*")))
                if has_active_ocg and active_ocg:
                    layer_name_c = active_ocg
                else:
                    layer_name_c, sig_c = _make_style_layer_name(
                        is_fill=is_fill and not is_stroke,
                        stroke_rgb=gs.stroke_rgb,
                        fill_rgb=gs.fill_rgb,
                        lw_mm=lw_mm,
                        dash=gs.dash,
                    )
                    data.style_signatures[layer_name_c] = sig_c
                clip_g_c = gs.clip_poly_mm if gs.clip_poly_mm is not None else box(*cbox)
                for ap in assembled:
                    if len(data.items) >= max_items_per_page:
                        data.truncated_count += 1
                        return
                    ab = ap.bounds
                    if ab[2] < cbox[0] - 1e-4 or ab[0] > cbox[2] + 1e-4 or ab[3] < cbox[1] - 1e-4 or ab[1] > cbox[3] + 1e-4:
                        data.clipped_out_count += 1
                        continue
                    needs_c = (
                        gs.clip_poly_mm is not None
                        or ab[0] < cbox[0] - 1e-3
                        or ab[2] > cbox[2] + 1e-3
                        or ab[1] < cbox[1] - 1e-3
                        or ab[3] > cbox[3] + 1e-3
                    )
                    out_p: Any = ap.intersection(clip_g_c) if needs_c else ap
                    if out_p.geom_type == "GeometryCollection":
                        poly_parts = [sub for sub in out_p.geoms if sub.geom_type == "Polygon" and sub.area > 0.02]
                        if not poly_parts:
                            continue
                        out_p = poly_parts[0]
                        for sub in poly_parts[1:]:
                            out_p = out_p.union(sub)
                    if out_p.is_empty or out_p.area <= 0.02:
                        continue
                    if is_fill and not is_stroke and out_p.area >= 0.94 * page_area_mm2:
                        continue
                    if abs(x_offset_mm) > 1e-6:
                        out_p = _shift_geom_x(out_p, x_offset_mm)
                    h_id_c = _next_handle("PF" if is_fill else "PP")
                    gkind_c = "hatch" if (is_fill and not is_stroke) else "closed_poly"
                    data.items.append(
                        ExtractedGeomItem(
                            handle=h_id_c,
                            root_handle=h_id_c,
                            layer=layer_name_c,
                            dxftype="PDF_FILL" if gkind_c == "hatch" else "PDF_POLY",
                            geom_kind=gkind_c,
                            geom=out_p,
                            raw_length=float(out_p.length),
                            raw_area=float(out_p.area),
                            is_closed=True,
                        )
                    )
                return

        for raw_pts, closed_flag in subpaths:
            if len(data.items) >= max_items_per_page:
                data.truncated_count += 1
                return
            if len(raw_pts) < 2:
                continue

            # Bounding box in paper mm (pre-offset)
            xs = [p[0] for p in raw_pts]
            ys = [p[1] for p in raw_pts]
            bminx, bmaxx = min(xs), max(xs)
            bminy, bmaxy = min(ys), max(ys)
            bw, bh = bmaxx - bminx, bmaxy - bminy

            # Fast clip-box reject
            if bmaxx < cbox[0] - 1e-4 or bminx > cbox[2] + 1e-4 or bmaxy < cbox[1] - 1e-4 or bminy > cbox[3] + 1e-4:
                data.clipped_out_count += 1
                continue

            is_closed = closed_flag or force_close
            if (
                not is_closed
                and len(raw_pts) >= 4
                and math.hypot(raw_pts[-1][0] - raw_pts[0][0], raw_pts[-1][1] - raw_pts[0][1]) <= 0.05
            ):
                is_closed = True

            # Detect tiny glyph-outline paths without stealing smooth stroked arcs (pipe bends, door swings, elbows).
            # TrueType/SHX text outlines are either filled/closed neutral-ink micro-contours or tiny neutral strokes
            # with sharp direction reversals; smooth open circular/Bezier arcs (monotonic curvature) stay on their real layer!
            is_outlined_glyph = False
            if bw <= 4.5 and bh <= 4.5 and len(raw_pts) >= 4:
                active_rgb = gs.fill_rgb if (is_fill and not is_stroke) else gs.stroke_rgb
                mx_c, mn_c = max(active_rgb), min(active_rgb)
                is_neutral_ink = (mx_c < 0.25) or ((mx_c - mn_c) / max(mx_c, 1e-4) < 0.18)
                is_smooth_open_arc = False
                if is_stroke and not is_fill and not is_closed and len(raw_pts) >= 4:
                    # Check monotonic turning sign + no sharp corner (> 75 deg) -> smooth circular arc / pipe bend!
                    signs: set[int] = set()
                    sharp_corner = False
                    for idx_p in range(1, len(raw_pts) - 1):
                        v1x = raw_pts[idx_p][0] - raw_pts[idx_p - 1][0]
                        v1y = raw_pts[idx_p][1] - raw_pts[idx_p - 1][1]
                        v2x = raw_pts[idx_p + 1][0] - raw_pts[idx_p][0]
                        v2y = raw_pts[idx_p + 1][1] - raw_pts[idx_p][1]
                        l1 = math.hypot(v1x, v1y)
                        l2 = math.hypot(v2x, v2y)
                        if l1 > 1e-5 and l2 > 1e-5:
                            dot = (v1x * v2x + v1y * v2y) / (l1 * l2)
                            if dot < 0.25:
                                sharp_corner = True
                                break
                            cross = v1x * v2y - v1y * v2x
                            if abs(cross) > 1e-6 * l1 * l2:
                                signs.add(1 if cross > 0 else -1)
                    if not sharp_corner and len(signs) <= 1:
                        is_smooth_open_arc = True

                if is_neutral_ink and not is_smooth_open_arc:
                    data.micro_glyph_stroke_count += 1
                    if heavy_mode and bw <= 1.2 and bh <= 1.2:
                        continue
                    if len(raw_pts) >= 6 and (is_fill or is_closed or (bw <= 3.0 and bh <= 3.0)):
                        is_outlined_glyph = True

            # Heavy stream noise suppression: skip sub-0.18mm micro-ticks/hatch specks
            if heavy_mode and bw < 0.18 and bh < 0.18:
                continue

            # Determine real native/style layer first; tightly-kerned outlined glyph words (>= 2-3 adjacent micro-paths)
            # are promoted to PDF_OUTLINED_TEXT in a spatial post-pass so isolated circular/square columns on OCG or
            # flattened layers are NEVER stolen while real outlined SHX/TT text strings on any layer ARE cleanly isolated!
            if has_active_ocg and active_ocg:
                layer_name = active_ocg
            else:
                layer_name, sig = _make_style_layer_name(
                    is_fill=is_fill and not is_stroke,
                    stroke_rgb=gs.stroke_rgb,
                    fill_rgb=gs.fill_rgb,
                    lw_mm=lw_mm,
                    dash=gs.dash,
                )
                data.style_signatures[layer_name] = sig

            # Handle filled / closed polygons
            if (is_fill or is_closed) and len(raw_pts) >= 3:
                ring = list(raw_pts)
                if math.hypot(ring[-1][0] - ring[0][0], ring[-1][1] - ring[0][1]) > 1e-5:
                    ring.append(ring[0])
                if len(ring) >= 4:
                    poly: Any = Polygon(ring)
                    if not poly.is_valid:
                        poly = poly.buffer(0)
                    # Real clip against active clip box/polygon (including non-rectangular clip_poly_mm!)
                    if not poly.is_empty:
                        needs_clip = (
                            gs.clip_poly_mm is not None
                            or bminx < cbox[0] - 1e-3
                            or bmaxx > cbox[2] + 1e-3
                            or bminy < cbox[1] - 1e-3
                            or bmaxy > cbox[3] + 1e-3
                        )
                        if needs_clip:
                            clip_g = gs.clip_poly_mm if gs.clip_poly_mm is not None else box(*cbox)
                            poly = poly.intersection(clip_g)
                            if poly.geom_type == "GeometryCollection":
                                pparts = [sub for sub in poly.geoms if sub.geom_type == "Polygon" and sub.area > 0.02]
                                if pparts:
                                    poly = pparts[0]
                                    for sub in pparts[1:]:
                                        poly = poly.union(sub)
                                else:
                                    poly = Polygon()
                    if not poly.is_empty and poly.area > 0.02:
                        # Skip full-sheet opaque background rectangles (> 94% of page area)
                        if is_fill and not is_stroke and poly.area >= 0.94 * page_area_mm2:
                            continue
                        # Shift into unified multi-page horizontal strip coordinates
                        if abs(x_offset_mm) > 1e-6:
                            poly = _shift_geom_x(poly, x_offset_mm)
                        h_id = _next_handle("PF" if is_fill else "PP")
                        gkind = "hatch" if (is_fill and not is_stroke) else "closed_poly"
                        data.items.append(
                            ExtractedGeomItem(
                                handle=h_id,
                                root_handle=h_id,
                                layer=layer_name,
                                dxftype="PDF_FILL" if gkind == "hatch" else "PDF_POLY",
                                geom_kind=gkind,
                                geom=poly,
                                raw_length=float(poly.length),
                                raw_area=float(poly.area),
                                is_closed=True,
                            )
                        )
                        if is_outlined_glyph:
                            _pa = float(poly.area)
                            _pp = float(poly.length)
                            _ha = float(poly.convex_hull.area)
                            _circ = (4.0 * math.pi * _pa / (_pp * _pp)) if _pp > 1e-6 else 0.0
                            _conv = (_pa / _ha) if _ha > 1e-6 else 1.0
                            glyph_cand_indices.append((len(data.items) - 1, (_conv < 0.90 or _circ < 0.78)))
                        if not is_stroke:
                            continue
                        # When both fill & stroke (B/b), don't emit a duplicate boundary line on the same layer
                        continue

            # Handle stroked open line / polyline / curve segments with exact Liang-Barsky clipping
            if is_stroke:
                clipped_runs: list[list[tuple[float, float]]] = []
                cur_run: list[tuple[float, float]] = []
                for i in range(len(raw_pts) - 1):
                    seg = _clip_segment_liang_barsky(
                        raw_pts[i][0], raw_pts[i][1], raw_pts[i + 1][0], raw_pts[i + 1][1], cbox
                    )
                    if seg is None:
                        data.clipped_out_count += 1
                        if len(cur_run) >= 2:
                            clipped_runs.append(cur_run)
                        cur_run = []
                        continue
                    sp0, sp1 = seg
                    if math.hypot(sp1[0] - sp0[0], sp1[1] - sp0[1]) <= 1e-5:
                        continue
                    if not cur_run:
                        cur_run = [sp0, sp1]
                    elif math.hypot(sp0[0] - cur_run[-1][0], sp0[1] - cur_run[-1][1]) <= 1e-3:
                        cur_run.append(sp1)
                    else:
                        if len(cur_run) >= 2:
                            clipped_runs.append(cur_run)
                        cur_run = [sp0, sp1]
                if len(cur_run) >= 2:
                    clipped_runs.append(cur_run)

                for run in clipped_runs:
                    if len(data.items) >= max_items_per_page:
                        data.truncated_count += 1
                        return
                    run_ls: Any = LineString(run)
                    if gs.clip_poly_mm is not None:
                        try:
                            run_ls = run_ls.intersection(gs.clip_poly_mm)
                        except Exception:
                            pass
                    ls_parts: list[LineString] = []
                    if run_ls.geom_type == "LineString":
                        ls_parts = [run_ls]
                    elif run_ls.geom_type in ("MultiLineString", "GeometryCollection"):
                        ls_parts = [sub for sub in run_ls.geoms if sub.geom_type == "LineString"]
                    for lp_part in ls_parts:
                        if len(data.items) >= max_items_per_page:
                            data.truncated_count += 1
                            return
                        p_coords = list(lp_part.coords)
                        shifted = [(p[0] + x_offset_mm, p[1]) for p in p_coords] if abs(x_offset_mm) > 1e-6 else p_coords
                        ls = LineString(shifted)
                        slen = float(ls.length)
                        if slen <= 0.05:
                            continue
                        gap = math.hypot(shifted[-1][0] - shifted[0][0], shifted[-1][1] - shifted[0][1]) if len(shifted) >= 3 else 0.0
                        h_id = _next_handle("PL")
                        data.items.append(
                            ExtractedGeomItem(
                                handle=h_id,
                                root_handle=h_id,
                                layer=layer_name,
                                dxftype="PDF_LINE" if len(shifted) == 2 else "PDF_PATH",
                                geom_kind="open_poly" if len(shifted) >= 3 else "curve_or_line",
                                geom=ls,
                                raw_length=slen,
                                raw_area=0.0,
                                is_closed=False,
                                open_gap_raw=gap,
                            )
                        )
                        if is_outlined_glyph:
                            glyph_cand_indices.append((len(data.items) - 1, True))

    def _run_stream(
        raw_bytes: bytes,
        resources: Any,
        init_gs: _GState,
        ocg_stack: list[str | None],
        depth: int = 0,
    ) -> None:
        nonlocal heavy_mode
        if not raw_bytes or depth > 8:
            return
        if len(raw_bytes) >= 2_000_000:
            heavy_mode = True

        props_ocg = _resolve_props_ocg_map(resources)
        res_obj = resources.get_object() if isinstance(resources, IndirectObject) else (resources or {})
        xobjects = res_obj.get("/XObject") if isinstance(res_obj, DictionaryObject) else None
        xobj_dict = xobjects.get_object() if xobjects is not None else None

        gs = init_gs.copy()
        gs_stack: list[_GState] = []
        operands: list[bytes] = []
        in_array = False
        array_buf: list[bytes] = []

        # Active path builder in upright paper mm
        subpaths: list[tuple[list[tuple[float, float]], bool]] = []
        cur_sub: list[tuple[float, float]] = []
        cur_pt: tuple[float, float] = (0.0, 0.0)
        pending_clip = False
        active_ocg = next((x for x in reversed(ocg_stack) if x), None)

        for m in _PDF_TOKEN_RE.finditer(raw_bytes):
            tok = m.group(0)
            b0 = tok[0]
            # Skip comments & literal/hex strings quickly
            if b0 == 37:  # '%'
                continue
            if b0 == 40 or b0 == 60:  # '(' or '<'
                if in_array:
                    array_buf.append(tok)
                else:
                    operands.append(tok)
                continue
            if tok == b"[":
                in_array = True
                array_buf = []
                continue
            if tok == b"]":
                in_array = False
                operands.append(b"[" + b" ".join(array_buf) + b"]")
                array_buf = []
                continue
            if in_array:
                array_buf.append(tok)
                continue

            # Numbers & names are operands
            if b0 == 47 or (48 <= b0 <= 57) or b0 in (43, 45, 46):  # '/', digit, '+', '-', '.'
                operands.append(tok)
                continue

            # Operator!
            op = tok
            if op == b"m":
                data.raw_path_op_count += 1
                if len(operands) >= 2:
                    x = _parse_float(operands[-2])
                    y = _parse_float(operands[-1])
                    if x is not None and y is not None:
                        if len(cur_sub) >= 2:
                            subpaths.append((cur_sub, False))
                        pt = _apply_ctm(gs.ctm, x, y)
                        cur_sub = [pt]
                        cur_pt = pt
                operands.clear()
            elif op == b"l":
                data.raw_path_op_count += 1
                if len(operands) >= 2:
                    x = _parse_float(operands[-2])
                    y = _parse_float(operands[-1])
                    if x is not None and y is not None:
                        pt = _apply_ctm(gs.ctm, x, y)
                        if not cur_sub:
                            cur_sub = [pt]
                        elif math.hypot(pt[0] - cur_sub[-1][0], pt[1] - cur_sub[-1][1]) > 1e-6:
                            cur_sub.append(pt)
                        cur_pt = pt
                operands.clear()
            elif op in (b"c", b"v", b"y"):
                data.raw_path_op_count += 1
                if op == b"c" and len(operands) >= 6:
                    vals = [_parse_float(operands[i]) for i in range(-6, 0)]
                    if all(v is not None for v in vals):
                        p1 = _apply_ctm(gs.ctm, vals[0], vals[1])  # type: ignore[arg-type]
                        p2 = _apply_ctm(gs.ctm, vals[2], vals[3])  # type: ignore[arg-type]
                        p3 = _apply_ctm(gs.ctm, vals[4], vals[5])  # type: ignore[arg-type]
                        pts = _flatten_cubic_bezier(cur_pt, p1, p2, p3, max_sagitta_mm=0.08 if heavy_mode else 0.03)
                        if not cur_sub:
                            cur_sub = [cur_pt]
                        cur_sub.extend(pts)
                        cur_pt = p3
                elif op in (b"v", b"y") and len(operands) >= 4:
                    vals = [_parse_float(operands[i]) for i in range(-4, 0)]
                    if all(v is not None for v in vals):
                        qa = _apply_ctm(gs.ctm, vals[0], vals[1])  # type: ignore[arg-type]
                        qb = _apply_ctm(gs.ctm, vals[2], vals[3])  # type: ignore[arg-type]
                        p1, p2, p3 = (cur_pt, qa, qb) if op == b"v" else (qa, qb, qb)
                        pts = _flatten_cubic_bezier(cur_pt, p1, p2, p3, max_sagitta_mm=0.08 if heavy_mode else 0.03)
                        if not cur_sub:
                            cur_sub = [cur_pt]
                        cur_sub.extend(pts)
                        cur_pt = p3
                operands.clear()
            elif op == b"re":
                data.raw_path_op_count += 1
                if len(operands) >= 4:
                    vals = [_parse_float(operands[i]) for i in range(-4, 0)]
                    if all(v is not None for v in vals):
                        rx, ry, rw, rh = vals[0], vals[1], vals[2], vals[3]  # type: ignore[misc]
                        if len(cur_sub) >= 2:
                            subpaths.append((cur_sub, False))
                        r_pts = [
                            _apply_ctm(gs.ctm, rx, ry),
                            _apply_ctm(gs.ctm, rx + rw, ry),
                            _apply_ctm(gs.ctm, rx + rw, ry + rh),
                            _apply_ctm(gs.ctm, rx, ry + rh),
                        ]
                        subpaths.append((r_pts, True))
                        cur_sub = []
                        cur_pt = r_pts[0]
                operands.clear()
            elif op == b"h":
                if len(cur_sub) >= 2:
                    subpaths.append((cur_sub, True))
                    cur_pt = cur_sub[0]
                cur_sub = []
                operands.clear()
            elif op in _CLIP_OPS:
                pending_clip = True
                operands.clear()
            elif op in _PATH_PAINT_OPS:
                if len(cur_sub) >= 2:
                    subpaths.append((cur_sub, op in (b"s", b"b", b"b*")))
                cur_sub = []
                if pending_clip and subpaths:
                    # Intersect active clip box (Upgrade #1: Real W/W* Viewport Clipping!)
                    all_xs = [p[0] for sp, _ in subpaths for p in sp]
                    all_ys = [p[1] for sp, _ in subpaths for p in sp]
                    if all_xs and all_ys:
                        nx0 = max(gs.clip_box_mm[0], min(all_xs))
                        ny0 = max(gs.clip_box_mm[1], min(all_ys))
                        nx1 = min(gs.clip_box_mm[2], max(all_xs))
                        ny1 = min(gs.clip_box_mm[3], max(all_ys))
                        if nx1 > nx0 and ny1 > ny0:
                            gs.clip_box_mm = (nx0, ny0, nx1, ny1)
                            c_area = (nx1 - nx0) * (ny1 - ny0)
                            ratio = c_area / page_area_mm2
                            if 0.04 <= ratio <= 0.88:
                                vkey = (round(nx0), round(ny0), round(nx1), round(ny1))
                                if vkey not in clip_vp_map:
                                    clip_vp_map[vkey] = PDFClipViewport(
                                        bbox_mm=(round(nx0, 3), round(ny0, 3), round(nx1, 3), round(ny1, 3)),
                                        area_ratio=round(ratio, 4),
                                    )
                            if len(subpaths) == 1 and len(subpaths[0][0]) >= 4:
                                try:
                                    cpoly: Any = Polygon(subpaths[0][0])
                                    if not cpoly.is_valid:
                                        cpoly = cpoly.buffer(0)
                                    is_non_rect = len(subpaths[0][0]) >= 5 or abs(cpoly.area - c_area) > 0.05 * max(c_area, 1.0)
                                    if is_non_rect or gs.clip_poly_mm is not None:
                                        prior = gs.clip_poly_mm if gs.clip_poly_mm is not None else box(*gs.clip_box_mm)
                                        inter_cp = prior.intersection(cpoly)
                                        if inter_cp.is_empty or inter_cp.area <= 0.5:
                                            gs.clip_empty = True
                                        elif inter_cp.geom_type == "Polygon":
                                            gs.clip_poly_mm = inter_cp
                                except Exception:
                                    pass
                        else:
                            gs.clip_empty = True
                    pending_clip = False
                if op != b"n" and subpaths:
                    _emit_subpaths(subpaths, op, gs, active_ocg)
                subpaths = []
                operands.clear()
            elif op == b"q":
                gs_stack.append(gs.copy())
                operands.clear()
            elif op == b"Q":
                if gs_stack:
                    gs = gs_stack.pop()
                operands.clear()
            elif op == b"cm":
                if len(operands) >= 6:
                    vals = [_parse_float(operands[i]) for i in range(-6, 0)]
                    if all(v is not None for v in vals):
                        m_new = (vals[0], vals[1], vals[2], vals[3], vals[4], vals[5])  # type: ignore[misc]
                        gs.ctm = _mul_ctm(m_new, gs.ctm)
                operands.clear()
            elif op == b"w":
                if operands:
                    lw = _parse_float(operands[-1])
                    if lw is not None and lw >= 0.0:
                        gs.line_width = lw
                operands.clear()
            elif op == b"d":
                if len(operands) >= 2 and operands[-2].startswith(b"["):
                    inner = operands[-2][1:-1].strip()
                    if not inner:
                        gs.dash = ()
                    else:
                        nums = []
                        for part in inner.split():
                            fv = _parse_float(part)
                            if fv is not None and fv > 0:
                                nums.append(round(fv * 10))
                        gs.dash = tuple(nums[:4])
                operands.clear()
            elif op == b"RG" and len(operands) >= 3:
                vals = [_parse_float(operands[i]) for i in range(-3, 0)]
                if all(v is not None for v in vals):
                    gs.stroke_rgb = (vals[0], vals[1], vals[2])  # type: ignore[misc]
                operands.clear()
            elif op == b"rg" and len(operands) >= 3:
                vals = [_parse_float(operands[i]) for i in range(-3, 0)]
                if all(v is not None for v in vals):
                    gs.fill_rgb = (vals[0], vals[1], vals[2])  # type: ignore[misc]
                operands.clear()
            elif op == b"G" and operands:
                gv = _parse_float(operands[-1])
                if gv is not None:
                    gs.stroke_rgb = (gv, gv, gv)
                operands.clear()
            elif op == b"g" and operands:
                gv = _parse_float(operands[-1])
                if gv is not None:
                    gs.fill_rgb = (gv, gv, gv)
                operands.clear()
            elif op == b"K" and len(operands) >= 4:
                vals = [_parse_float(operands[i]) for i in range(-4, 0)]
                if all(v is not None for v in vals):
                    c_v, m_v, y_v, k_v = vals[0], vals[1], vals[2], vals[3]  # type: ignore[misc]
                    gs.stroke_rgb = ((1 - c_v) * (1 - k_v), (1 - m_v) * (1 - k_v), (1 - y_v) * (1 - k_v))
                operands.clear()
            elif op == b"k" and len(operands) >= 4:
                vals = [_parse_float(operands[i]) for i in range(-4, 0)]
                if all(v is not None for v in vals):
                    c_v, m_v, y_v, k_v = vals[0], vals[1], vals[2], vals[3]  # type: ignore[misc]
                    gs.fill_rgb = ((1 - c_v) * (1 - k_v), (1 - m_v) * (1 - k_v), (1 - y_v) * (1 - k_v))
                operands.clear()
            elif op in (b"SC", b"SCN") and operands:
                nums = [v for v in (_parse_float(o) for o in operands) if v is not None]
                if len(nums) == 1:
                    gs.stroke_rgb = (nums[0], nums[0], nums[0])
                elif len(nums) == 3:
                    gs.stroke_rgb = (nums[0], nums[1], nums[2])
                elif len(nums) >= 4:
                    c_v, m_v, y_v, k_v = nums[-4], nums[-3], nums[-2], nums[-1]
                    gs.stroke_rgb = ((1 - c_v) * (1 - k_v), (1 - m_v) * (1 - k_v), (1 - y_v) * (1 - k_v))
                operands.clear()
            elif op in (b"sc", b"scn") and operands:
                nums = [v for v in (_parse_float(o) for o in operands) if v is not None]
                if len(nums) == 1:
                    gs.fill_rgb = (nums[0], nums[0], nums[0])
                elif len(nums) == 3:
                    gs.fill_rgb = (nums[0], nums[1], nums[2])
                elif len(nums) >= 4:
                    c_v, m_v, y_v, k_v = nums[-4], nums[-3], nums[-2], nums[-1]
                    gs.fill_rgb = ((1 - c_v) * (1 - k_v), (1 - m_v) * (1 - k_v), (1 - y_v) * (1 - k_v))
                operands.clear()
            elif op == b"gs" and operands and resources is not None:
                try:
                    ext_gs_dict = resources.get("/ExtGState")
                    if ext_gs_dict is not None:
                        ext_gs_dict = ext_gs_dict.get_object()
                        gname = operands[-1].decode("latin-1", errors="ignore")
                        ge = ext_gs_dict.get(gname)
                        if ge is not None:
                            gobj = ge.get_object()
                            if "/LW" in gobj:
                                gs.line_width = float(gobj["/LW"])
                            if "/ca" in gobj:
                                gs.fill_alpha = float(gobj["/ca"])
                            if "/CA" in gobj:
                                gs.stroke_alpha = float(gobj["/CA"])
                except Exception:
                    pass
                operands.clear()
            elif op == b"BDC":
                pushed_ocg: str | None = None
                if len(operands) >= 2 and operands[-2] == b"/OC":
                    prop_key = operands[-1]
                    resolved_ocg = props_ocg.get(prop_key)
                    if resolved_ocg:
                        pushed_ocg = resolved_ocg
                        data.has_ocg_layers = True
                ocg_stack.append(pushed_ocg)
                if pushed_ocg:
                    active_ocg = pushed_ocg
                operands.clear()
            elif op == b"BMC":
                ocg_stack.append(None)
                operands.clear()
            elif op == b"EMC":
                if ocg_stack:
                    ocg_stack.pop()
                active_ocg = next((x for x in reversed(ocg_stack) if x), None)
                operands.clear()
            elif op in (b"Tj", b"TJ", b"'", b'"'):
                data.raw_text_op_count += 1
                operands.clear()
            elif op == b"Do":
                if operands and xobj_dict is not None:
                    xname = operands[-1].decode("latin-1", errors="ignore")
                    xentry = xobj_dict.get(xname)
                    if xentry is not None:
                        xobj = xentry.get_object()
                        subtype = str(xobj.get("/Subtype", ""))
                        if subtype == "/Image":
                            # Image occupies unit square [0,0]..[1,1] under current CTM
                            corners = [
                                _apply_ctm(gs.ctm, 0.0, 0.0),
                                _apply_ctm(gs.ctm, 1.0, 0.0),
                                _apply_ctm(gs.ctm, 1.0, 1.0),
                                _apply_ctm(gs.ctm, 0.0, 1.0),
                            ]
                            ix0 = min(p[0] for p in corners)
                            iy0 = min(p[1] for p in corners)
                            ix1 = max(p[0] for p in corners)
                            iy1 = max(p[1] for p in corners)
                            iw_mm = max(1e-3, ix1 - ix0)
                            ih_mm = max(1e-3, iy1 - iy0)
                            # Measure true local image X/Y axis lengths under CTM so rotated scans never miscalculate DPI!
                            vec_x_mm = max(1e-3, math.hypot(corners[1][0] - corners[0][0], corners[1][1] - corners[0][1]))
                            vec_y_mm = max(1e-3, math.hypot(corners[3][0] - corners[0][0], corners[3][1] - corners[0][1]))
                            px_w = int(xobj.get("/Width", 0) or 0)
                            px_h = int(xobj.get("/Height", 0) or 0)
                            dpi_x = (px_w / (vec_x_mm / 25.4)) if px_w > 0 else 0.0
                            dpi_y = (px_h / (vec_y_mm / 25.4)) if px_h > 0 else 0.0
                            area_ratio = min(1.0, (iw_mm * ih_mm) / page_area_mm2)
                            data.images.append(
                                PDFImagePlacement(
                                    name=xname,
                                    page_index=page_index_1based,
                                    bbox_mm=(round(ix0, 3), round(iy0, 3), round(ix1, 3), round(iy1, 3)),
                                    pixel_width=px_w,
                                    pixel_height=px_h,
                                    dpi_x=round(dpi_x, 1),
                                    dpi_y=round(dpi_y, 1),
                                    area_ratio=round(area_ratio, 4),
                                )
                            )
                        elif subtype == "/Form":
                            fid = id(xobj)
                            if fid not in visited_forms:
                                visited_forms.add(fid)
                                data.form_xobject_count += 1
                                form_gs = gs.copy()
                                fmat = xobj.get("/Matrix")
                                if fmat is not None:
                                    fm = [float(v) for v in fmat.get_object()]
                                    if len(fm) == 6:
                                        form_gs.ctm = _mul_ctm((fm[0], fm[1], fm[2], fm[3], fm[4], fm[5]), form_gs.ctm)
                                fbbox = xobj.get("/BBox")
                                if fbbox is not None:
                                    fb = [float(v) for v in fbbox.get_object()]
                                    if len(fb) == 4:
                                        fc = [
                                            _apply_ctm(form_gs.ctm, fb[0], fb[1]),
                                            _apply_ctm(form_gs.ctm, fb[2], fb[1]),
                                            _apply_ctm(form_gs.ctm, fb[2], fb[3]),
                                            _apply_ctm(form_gs.ctm, fb[0], fb[3]),
                                        ]
                                        fx0 = max(form_gs.clip_box_mm[0], min(p[0] for p in fc))
                                        fy0 = max(form_gs.clip_box_mm[1], min(p[1] for p in fc))
                                        fx1 = min(form_gs.clip_box_mm[2], max(p[0] for p in fc))
                                        fy1 = min(form_gs.clip_box_mm[3], max(p[1] for p in fc))
                                        if fx1 > fx0 and fy1 > fy0:
                                            form_gs.clip_box_mm = (fx0, fy0, fx1, fy1)
                                        else:
                                            form_gs.clip_empty = True
                                if not form_gs.clip_empty:
                                    form_res = xobj.get("/Resources") or resources
                                    try:
                                        form_bytes = xobj.get_data()
                                    except Exception:
                                        form_bytes = b""
                                    _run_stream(form_bytes, form_res, form_gs, list(ocg_stack), depth=depth + 1)
                                visited_forms.discard(fid)
                operands.clear()
            else:
                operands.clear()

    init_gs = _GState(
        ctm=page_to_mm,
        clip_box_mm=(0.0, 0.0, paper_w_mm, paper_h_mm),
    )
    raw_page_bytes = _get_stream_bytes(page.get("/Contents"))
    _run_stream(raw_page_bytes, page.get("/Resources"), init_gs, [])

    # Post-pass: Spatial Glyph-Run Isolation for PDF_OUTLINED_TEXT.
    # Outlined text glyphs occur in tightly-kerned runs (edge-to-edge gap <= 2.6 mm, >= 3 contours or >= 2 with non-convex glyph).
    # Isolated small circular/square columns (spacing >= 10 mm) stay 100% protected on their true OCG or style layer!
    if len(glyph_cand_indices) >= 2:
        g_rad = 2.6
        g_cell = 5.2
        g_grid: dict[tuple[int, int], list[int]] = defaultdict(list)
        g_boxes: list[tuple[float, float, float, float]] = []
        for gi, (item_idx, _non_conv) in enumerate(glyph_cand_indices):
            gb = data.items[item_idx].geom.bounds
            g_boxes.append(gb)
            for gx in range(int((gb[0] - g_rad) // g_cell), int((gb[2] + g_rad) // g_cell) + 1):
                for gy in range(int((gb[1] - g_rad) // g_cell), int((gb[3] + g_rad) // g_cell) + 1):
                    g_grid[(gx, gy)].append(gi)
        g_par = list(range(len(glyph_cand_indices)))

        def _gfind(x: int) -> int:
            while g_par[x] != x:
                g_par[x] = g_par[g_par[x]]
                x = g_par[x]
            return x

        for bucket in g_grid.values():
            if len(bucket) < 2:
                continue
            for bi in range(len(bucket)):
                i_a = bucket[bi]
                ax0, ay0, ax1, ay1 = g_boxes[i_a]
                for bj in range(bi + 1, len(bucket)):
                    i_b = bucket[bj]
                    bx0, by0, bx1, by1 = g_boxes[i_b]
                    dx_e = max(0.0, bx0 - ax1, ax0 - bx1)
                    dy_e = max(0.0, by0 - ay1, ay0 - by1)
                    if dx_e <= g_rad and dy_e <= g_rad:
                        ra, rb = _gfind(i_a), _gfind(i_b)
                        if ra != rb:
                            g_par[rb] = ra
        g_comps: dict[int, list[int]] = defaultdict(list)
        for gi in range(len(glyph_cand_indices)):
            g_comps[_gfind(gi)].append(gi)
        for comp in g_comps.values():
            if len(comp) >= 3 or (len(comp) == 2 and any(glyph_cand_indices[gi][1] for gi in comp)):
                for gi in comp:
                    item_idx = glyph_cand_indices[gi][0]
                    data.items[item_idx].layer = "PDF_OUTLINED_TEXT"

    if seen_ocgs_in_stream:
        data.has_ocg_layers = True
        for nm in sorted(seen_ocgs_in_stream):
            if nm not in data.ocg_names:
                data.ocg_names.append(nm)

    # Keep non-trivial clip viewports that actually hold drawing geometry
    data.clip_viewports = sorted(
        [vp for vp in clip_vp_map.values() if vp.primitive_count >= 1 and vp.area_ratio >= 0.04],
        key=lambda v: v.area_ratio,
        reverse=True,
    )
    return data


def _shift_geom_x(geom: Any, dx: float) -> Any:
    """Translates a Polygon or MultiPolygon along X without requiring shapely.affinity."""
    gtype = geom.geom_type
    if gtype == "Polygon":
        ext = [(float(x) + dx, float(y)) for x, y in geom.exterior.coords]
        holes = [[(float(x) + dx, float(y)) for x, y in ring.coords] for ring in geom.interiors]
        return Polygon(ext, holes)
    if gtype == "MultiPolygon":
        parts = [_shift_geom_x(sub, dx) for sub in geom.geoms]
        if not parts:
            return geom
        acc = parts[0]
        for sub in parts[1:]:
            acc = acc.union(sub)
        return acc
    if gtype == "GeometryCollection":
        parts = [_shift_geom_x(sub, dx) for sub in geom.geoms if sub.geom_type == "Polygon" and sub.area > 1e-6]
        if not parts:
            return geom
        acc = parts[0]
        for sub in parts[1:]:
            acc = acc.union(sub)
        return acc
    if gtype == "LineString":
        return LineString([(float(x) + dx, float(y)) for x, y in geom.coords])
    return geom


def summarize_stream_layers(items: list[ExtractedGeomItem]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for it in items:
        counts[it.layer] += 1
    return dict(counts)
