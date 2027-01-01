"""Deterministic High-Contrast Visual Layer Disambiguator and Per-Quantity Visual Proof Renderer."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
from matplotlib.collections import LineCollection
from matplotlib.path import Path as MplPath
from matplotlib.ticker import FuncFormatter

from ._geom_compat import MultiPolygon, Point, Polygon, STRtree, box

if TYPE_CHECKING:
    from .adapters.dxf_adapter import DXFAdapter
    from .adapters.ifc_adapter import ExtractedIFCElement
    from .adapters.pdf_adapter import PDFAdapter
from .geometry_ops import ExtractedGeomItem
from .intelligence import DecodedTextEntity
from .licensing import LicenseInfo, resolve_active_license
from .models import QTOEntityRow, QTOGroupSummary, VisualProofMode


def _apply_proof_attribution(
    fig: Any,
    active_license: LicenseInfo,
    *,
    group_key: str = "",
) -> dict[str, str]:
    """Applies subtle bottom-right corner attribution in Free Edition and returns embedded PNG metadata."""
    stamp = active_license.proof_stamp_text()
    if stamp:
        fig.tight_layout(rect=(0.0, 0.042, 1.0, 1.0))
        fig.text(
            0.988,
            0.011,
            _sanitize_mpl_text(stamp),
            ha="right",
            va="bottom",
            fontsize=6.8,
            color="#64748B",
            alpha=0.86,
            bbox={"boxstyle": "round,pad=0.24", "fc": "#F8FAFC", "ec": "#CBD5E1", "lw": 0.6, "alpha": 0.90},
            parse_math=False,
        )
    else:
        fig.tight_layout()
    return active_license.png_metadata(group_key=group_key)


def _safe_filename(name: str) -> str:
    raw = (name or "").strip()
    cleaned = re.sub(r"[^A-Za-z0-9_\-]+", "_", raw).strip("_")
    # Append deterministic SHA-256 suffix whenever truncation, punctuation folding, or non-ASCII could collide
    if not cleaned or not raw.isascii() or cleaned != raw or len(cleaned) > 50:
        h8 = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:8]
        stem = cleaned[:48].rstrip("_")
        return f"{stem}_{h8}" if stem else f"layer_{h8}"
    return cleaned


def _is_finite_bbox(b: Sequence[Any]) -> bool:
    return len(b) == 4 and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in b)


def _ring_signed_area_shifted(coords: Sequence[tuple[float, float]]) -> float:
    """Origin-shifted shoelace signed area (immune to float64 cancellation at UTM coordinates)."""
    if len(coords) < 3:
        return 0.0
    x0, y0 = float(coords[0][0]), float(coords[0][1])
    acc = 0.0
    n = len(coords)
    for i in range(n):
        ax, ay = float(coords[i][0]) - x0, float(coords[i][1]) - y0
        bx, by = float(coords[(i + 1) % n][0]) - x0, float(coords[(i + 1) % n][1]) - y0
        acc += ax * by - bx * ay
    return 0.5 * acc


def _orient_closed_ring(coords: Sequence[tuple[float, float]], *, ccw: bool) -> list[tuple[float, float]]:
    pts = [(float(x), float(y)) for x, y in coords if math.isfinite(float(x)) and math.isfinite(float(y))]
    if len(pts) < 3:
        return []
    if pts[0] != pts[-1]:
        pts.append(pts[0])
    if len(pts) < 4:
        return []
    area = _ring_signed_area_shifted(pts[:-1])
    if (ccw and area < 0.0) or (not ccw and area > 0.0):
        pts.reverse()
    return pts


def _add_polygon_patch(
    ax: Any,
    exterior: Sequence[tuple[float, float]],
    interiors: Sequence[Sequence[tuple[float, float]]] = (),
    **patch_kwargs: Any,
) -> None:
    """Adds a compound Matplotlib PathPatch with CCW outer ring and CW interior holes so cutouts stay hollow."""
    ext_ring = _orient_closed_ring(exterior, ccw=True)
    if not ext_ring:
        return
    verts: list[tuple[float, float]] = []
    codes: list[int] = []

    def _append_ring(ring: list[tuple[float, float]]) -> None:
        verts.extend(ring)
        codes.append(MplPath.MOVETO)
        if len(ring) > 2:
            codes.extend([MplPath.LINETO] * (len(ring) - 2))
        codes.append(MplPath.CLOSEPOLY)

    _append_ring(ext_ring)
    for hole in interiors:
        h_ring = _orient_closed_ring(hole, ccw=False)
        if h_ring:
            _append_ring(h_ring)

    patch = mpatches.PathPatch(MplPath(verts, codes), **patch_kwargs)
    ax.add_patch(patch)


def _add_shapely_poly_patch(
    ax: Any,
    poly: Any,
    *,
    scale: float = 1.0,
    **patch_kwargs: Any,
) -> None:
    if poly is None or poly.is_empty:
        return
    gtype = poly.geom_type
    if gtype == "Polygon":
        ext = [(float(x) * scale, float(y) * scale) for x, y in poly.exterior.coords]
        holes = [
            [(float(x) * scale, float(y) * scale) for x, y in interior.coords]
            for interior in poly.interiors
        ]
        _add_polygon_patch(ax, ext, holes, **patch_kwargs)
    elif gtype == "MultiPolygon":
        for sub in poly.geoms:
            _add_shapely_poly_patch(ax, sub, scale=scale, **patch_kwargs)


def _iter_xy_lines(geom: Any) -> list[list[tuple[float, float]]]:
    """Extracts 2D polyline coordinate sequences from any Shapely geometry for fast LineCollection plotting."""
    if geom is None or geom.is_empty:
        return []
    gtype = geom.geom_type
    if gtype == "LineString":
        return [[(float(x), float(y)) for x, y in geom.coords]]
    if gtype == "MultiLineString":
        out = []
        for sub in geom.geoms:
            out.append([(float(x), float(y)) for x, y in sub.coords])
        return out
    if gtype == "Polygon":
        out = [[(float(x), float(y)) for x, y in geom.exterior.coords]]
        for interior in geom.interiors:
            out.append([(float(x), float(y)) for x, y in interior.coords])
        return out
    if gtype == "MultiPolygon":
        out = []
        for poly in geom.geoms:
            out.extend(_iter_xy_lines(poly))
        return out
    if gtype == "GeometryCollection":
        out = []
        for sub in geom.geoms:
            out.extend(_iter_xy_lines(sub))
        return out
    return []


def _find_densest_cluster_bbox(geoms: Sequence[Any], canvas_bbox: list[float]) -> list[float]:
    """Finds a focused zoom window around the highest-density spatial cluster of target entities."""
    valid_bounds = [g.bounds for g in geoms if g is not None and not g.is_empty]
    if not valid_bounds:
        return canvas_bbox

    if len(valid_bounds) <= 4:
        minx = min(b[0] for b in valid_bounds)
        miny = min(b[1] for b in valid_bounds)
        maxx = max(b[2] for b in valid_bounds)
        maxy = max(b[3] for b in valid_bounds)
    else:
        # Grid density voting (6x6 grid over target layer extent)
        tminx = min(b[0] for b in valid_bounds)
        tminy = min(b[1] for b in valid_bounds)
        tmaxx = max(b[2] for b in valid_bounds)
        tmaxy = max(b[3] for b in valid_bounds)
        tw = max(1e-3, tmaxx - tminx)
        th = max(1e-3, tmaxy - tminy)
        nx, ny = 5, 5
        best_count = -1
        best_box = [tminx, tminy, tmaxx, tmaxy]
        for ix in range(nx):
            for iy in range(ny):
                wx0 = tminx + (ix / nx) * tw
                wy0 = tminy + (iy / ny) * th
                wx1 = tminx + min(1.0, (ix + 2) / nx) * tw
                wy1 = tminy + min(1.0, (iy + 2) / ny) * th
                cnt = sum(
                    1 for b in valid_bounds
                    if not (b[2] < wx0 or b[0] > wx1 or b[3] < wy0 or b[1] > wy1)
                )
                if cnt > best_count:
                    best_count = cnt
                    best_box = [wx0, wy0, wx1, wy1]
        minx, miny, maxx, maxy = best_box

    cw = max(1e-3, canvas_bbox[2] - canvas_bbox[0])
    ch = max(1e-3, canvas_bbox[3] - canvas_bbox[1])
    w = max(maxx - minx, cw * 0.08)
    h = max(maxy - miny, ch * 0.08)
    pad_x = w * 0.25
    pad_y = h * 0.25
    cx, cy = (minx + maxx) * 0.5, (miny + maxy) * 0.5
    return [
        round(cx - w * 0.5 - pad_x, 4),
        round(cy - h * 0.5 - pad_y, 4),
        round(cx + w * 0.5 + pad_x, 4),
        round(cy + h * 0.5 + pad_y, 4),
    ]


def _sanitize_mpl_text(text: str) -> str:
    """Normalizes whitespace control chars and strips C0/C1, bidi overrides, and PUA glyphs before Matplotlib."""
    out = []
    for ch in str(text or ""):
        if ch in ("\r", "\n", "\t"):
            out.append(" ")
            continue
        cp = ord(ch)
        if (
            cp < 32
            or (0x7F <= cp <= 0x9F)
            or (0x202A <= cp <= 0x202E)
            or (0x2066 <= cp <= 0x2069)
            or (0xE000 <= cp <= 0xF8FF)
        ):
            continue
        out.append(ch)
    return re.sub(r" {2,}", " ", "".join(out)).strip()


def render_layer_disambiguation(
    adapter: DXFAdapter | PDFAdapter,
    target_layer: str,
    out_dir: Path,
    *,
    page_index: int | None = None,
    view_bbox: Sequence[float] | None = None,
    preloaded_entities: tuple[Any, Any, Any] | None = None,
    preloaded_backdrops: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Generates overview + high-DPI zoom PNG renders and spatial proximity JSON for an unknown CAD/PDF layer."""
    out_dir.mkdir(parents=True, exist_ok=True)
    items, block_refs, texts = preloaded_entities if preloaded_entities is not None else adapter.extract_entities()
    pdf_backdrops: list[dict[str, Any]] = []
    if preloaded_backdrops is not None:
        pdf_backdrops = list(preloaded_backdrops)
    elif adapter.__class__.__name__ == "PDFAdapter":
        from pypdf import PdfReader

        from .pdf_raster import deskew_rgb_image, render_pdf_page_rgb

        readers_cache: dict[str, PdfReader] = {}
        for prec in adapter.get_page_records():  # type: ignore[union-attr]
            if page_index is not None and int(prec.get("global_page_index", 0)) != page_index:
                continue
            sf = str(prec.get("source_file") or "")
            if not sf or not Path(sf).exists():
                continue
            if sf not in readers_cache:
                try:
                    readers_cache[sf] = PdfReader(sf)
                except Exception:
                    continue
            if int(prec.get("raw_path_op_count", 0)) > 120_000 and str(prec.get("page_mode", "")) == "TRUE_VECTOR":
                continue
            rgb = render_pdf_page_rgb(Path(sf), readers_cache[sf], int(prec.get("local_page_index", 1)), dpi=140)
            if rgb is not None:
                skew_deg = float(prec.get("skew_deg_corrected", 0.0) or 0.0)
                if abs(skew_deg) >= 0.25:
                    rgb = deskew_rgb_image(rgb, skew_deg)
                x0 = float(prec.get("x_offset_mm", 0.0))
                pw = float(prec.get("paper_width_mm", 297.0))
                ph = float(prec.get("paper_height_mm", 210.0))
                pdf_backdrops.append({"rgb": rgb, "extent": [x0, x0 + pw, 0.0, ph], "page_index": int(prec.get("global_page_index", 0))})

    # Optional page/view spatial crop for fast, focused multi-page PDF disambiguation.
    # Derive page scope_box directly from page_records (NEVER from pdf_backdrops, which may omit dense >120k-op pages!)
    scope_box = None
    if view_bbox is not None and len(view_bbox) == 4:
        scope_box = box(float(view_bbox[0]), float(view_bbox[1]), float(view_bbox[2]), float(view_bbox[3]))
    elif page_index is not None and adapter.__class__.__name__ == "PDFAdapter":
        matched_prec = next(
            (pr for pr in adapter.get_page_records() if int(pr.get("global_page_index", 0)) == int(page_index)),  # type: ignore[union-attr]
            None,
        )
        if matched_prec is not None:
            px0 = float(matched_prec.get("x_offset_mm", 0.0))
            pw = float(matched_prec.get("paper_width_mm", 297.0))
            ph = float(matched_prec.get("paper_height_mm", 210.0))
            scope_box = box(px0, 0.0, px0 + pw, ph)
        elif pdf_backdrops:
            pb = next((bd for bd in pdf_backdrops if bd.get("page_index") == page_index), None)
            if pb is not None:
                ex = pb["extent"]
                scope_box = box(ex[0], ex[2], ex[1], ex[3])
    if scope_box is not None:
        items = [it for it in items if it.geom is not None and not it.geom.is_empty and scope_box.intersects(it.geom)]
        block_refs = [br for br in block_refs if br.geom is not None and scope_box.intersects(br.geom)]
        texts = [t for t in texts if scope_box.contains(Point(t.x, t.y))]
        pdf_backdrops = [bd for bd in pdf_backdrops if scope_box.intersects(box(bd["extent"][0], bd["extent"][2], bd["extent"][1], bd["extent"][3]))]

    bg_lines: list[list[tuple[float, float]]] = []
    fg_lines: list[list[tuple[float, float]]] = []
    fg_polys: list[Polygon] = []
    fg_points: list[tuple[float, float]] = []
    fg_geoms: list[Any] = []

    for it in items:
        if it.geom is None or it.geom.is_empty:
            continue
        seqs = _iter_xy_lines(it.geom)
        if it.layer == target_layer:
            fg_lines.extend(seqs)
            fg_geoms.append(it.geom)
            if isinstance(it.geom, Polygon):
                fg_polys.append(it.geom)
            elif isinstance(it.geom, MultiPolygon):
                fg_polys.extend(list(it.geom.geoms))
        else:
            bg_lines.extend(seqs)

    for br in block_refs:
        if br.geom is None:
            continue
        pt = (float(br.geom.x), float(br.geom.y))
        if br.layer == target_layer:
            fg_points.append(pt)
            fg_geoms.append(br.geom)

    if not fg_geoms:
        raise ValueError(f"Layer '{target_layer}' has no renderable geometric entities.")

    all_bounds = [it.geom.bounds for it in items if it.geom is not None and not it.geom.is_empty]
    if all_bounds:
        canvas_bbox = [
            min(b[0] for b in all_bounds),
            min(b[1] for b in all_bounds),
            max(b[2] for b in all_bounds),
            max(b[3] for b in all_bounds),
        ]
    else:
        tb = [g.bounds for g in fg_geoms]
        canvas_bbox = [min(b[0] for b in tb), min(b[1] for b in tb), max(b[2] for b in tb), max(b[3] for b in tb)]

    # On multi-page PDFs, focus zoom_bbox onto the SINGLE densest page instead of spanning multiple pages side-by-side!
    single_page_area = max(
        ((bd["extent"][1] - bd["extent"][0]) * (bd["extent"][3] - bd["extent"][2]) for bd in pdf_backdrops),
        default=(canvas_bbox[2] - canvas_bbox[0]) * (canvas_bbox[3] - canvas_bbox[1]),
    )
    if len(pdf_backdrops) >= 2:
        best_page_geoms: list[Any] = []
        best_page_bbox = canvas_bbox
        for bd in pdf_backdrops:
            ex = bd["extent"]
            pbox = box(ex[0], ex[2], ex[1], ex[3])
            p_geoms = [g for g in fg_geoms if pbox.intersects(g)]
            if len(p_geoms) > len(best_page_geoms):
                best_page_geoms = p_geoms
                best_page_bbox = [ex[0], ex[2], ex[1], ex[3]]
        zoom_bbox = _find_densest_cluster_bbox(best_page_geoms or fg_geoms, best_page_bbox)
        # Keep zoom_bbox clipped cleanly within the selected page
        zoom_bbox = [
            max(best_page_bbox[0] - 5.0, zoom_bbox[0]),
            max(best_page_bbox[1] - 5.0, zoom_bbox[1]),
            min(best_page_bbox[2] + 5.0, zoom_bbox[2]),
            min(best_page_bbox[3] + 5.0, zoom_bbox[3]),
        ]
    else:
        zoom_bbox = _find_densest_cluster_bbox(fg_geoms, canvas_bbox)
    safe_name = _safe_filename(target_layer)
    overview_path = (out_dir / f"{safe_name}_overview.png").resolve()
    zoom_path = (out_dir / f"{safe_name}_zoom_context.png").resolve()

    # Proximity context extraction (nearest readable texts computed against entities INSIDE zoom_bbox, never distant pages)
    readable_texts = [t for t in texts if t.is_readable and t.text.strip()]
    nearby_texts_info: list[dict[str, Any]] = []
    if readable_texts:
        z_box_for_prox = box(*zoom_bbox)
        zoom_fg_geoms = [g for g in fg_geoms if z_box_for_prox.intersects(g)] or fg_geoms
        t_pts = [Point(t.x, t.y) for t in readable_texts]
        t_tree = STRtree(t_pts)
        union_fg = zoom_fg_geoms[0] if len(zoom_fg_geoms) == 1 else z_box_for_prox
        cand_idxs = t_tree.query(union_fg.buffer(max(zoom_bbox[2] - zoom_bbox[0], 1.0) * 0.35))
        scored: list[tuple[float, DecodedTextEntity]] = []
        for idx in cand_idxs:
            te = readable_texts[int(idx)]
            pt = Point(te.x, te.y)
            d = min(g.distance(pt) for g in zoom_fg_geoms[:120])
            scored.append((d, te))
        scored.sort(key=lambda x: x[0])
        seen_labels: set[str] = set()
        for dist, te in scored:
            clean_lbl = te.text.replace("\n", " ").strip()
            if clean_lbl in seen_labels:
                continue
            seen_labels.add(clean_lbl)
            nearby_texts_info.append({
                "text": clean_lbl[:80],
                "layer": te.layer,
                "distance_raw": round(dist, 4),
                "position": [round(te.x, 3), round(te.y, 3)],
            })
            if len(nearby_texts_info) >= 10:
                break

    nearby_blocks: dict[str, int] = {}
    z_box_geom = box(*zoom_bbox)
    other_brefs_in_zoom: list[tuple[float, float, str]] = []
    for br in block_refs:
        if br.geom is None:
            continue
        bname = br.effective_block_name or br.block_name
        if z_box_geom.contains(br.geom):
            nearby_blocks[bname] = nearby_blocks.get(bname, 0) + 1
            if br.layer != target_layer:
                other_brefs_in_zoom.append((float(br.geom.x), float(br.geom.y), bname))

    # 1. Render Overview PNG (adaptive aspect ratio prevents dead whitespace on multi-page PDF strips!)
    ov_w_raw = max(1e-3, canvas_bbox[2] - canvas_bbox[0])
    ov_h_raw = max(1e-3, canvas_bbox[3] - canvas_bbox[1])
    ov_aspect = ov_w_raw / ov_h_raw
    fig_w = min(22.0, max(9.5, 6.2 * min(ov_aspect, 3.5)))
    fig_h = max(5.2, min(9.0, fig_w / max(0.75, min(ov_aspect, 3.6))))
    fig, ax = plt.subplots(figsize=(fig_w, fig_h), dpi=160)
    fig.patch.set_facecolor("#FFFFFF")
    ax.set_facecolor("#FFFFFF")
    for bd in pdf_backdrops:
        ax.imshow(bd["rgb"], extent=bd["extent"], origin="upper", alpha=0.28, zorder=1)
    if bg_lines:
        ax.add_collection(LineCollection(bg_lines, colors="#64748B", linewidths=0.45, alpha=0.15, zorder=2))
    for poly in fg_polys[:500]:
        if poly.area > 0.45 * max(single_page_area, 1e-6):
            continue
        _add_shapely_poly_patch(ax, poly, facecolor="#FF1E1E", edgecolor="none", alpha=0.22, zorder=3)
    if fg_lines:
        ax.add_collection(LineCollection(fg_lines, colors="#FF1E1E", linewidths=1.8, alpha=0.95, zorder=4))
    if fg_points:
        px = [p[0] for p in fg_points]
        py = [p[1] for p in fg_points]
        ax.scatter(px, py, c="#FF1E1E", s=36, marker="o", zorder=5)

    # Zoom indicator box
    z_rect = mpatches.Rectangle(
        (zoom_bbox[0], zoom_bbox[1]),
        zoom_bbox[2] - zoom_bbox[0],
        zoom_bbox[3] - zoom_bbox[1],
        fill=False,
        edgecolor="#0044CC",
        linestyle="--",
        linewidth=1.3,
        zorder=6,
    )
    ax.add_patch(z_rect)
    pad_w = max(1e-3, (canvas_bbox[2] - canvas_bbox[0]) * 0.04)
    pad_h = max(1e-3, (canvas_bbox[3] - canvas_bbox[1]) * 0.04)
    ax.set_xlim(canvas_bbox[0] - pad_w, canvas_bbox[2] + pad_w)
    ax.set_ylim(canvas_bbox[1] - pad_h, canvas_bbox[3] + pad_h)
    ax.set_aspect("equal", adjustable="box")
    safe_layer_lbl = _sanitize_mpl_text(target_layer)
    ax.set_title(
        f"Layer Disambiguation Overview: '{safe_layer_lbl}' (Red = Target, Dashed Blue = Zoom Crop)",
        fontsize=10,
        fontweight="bold",
        parse_math=False,
    )
    ax.grid(True, linestyle=":", alpha=0.25)
    fig.tight_layout()
    fig.savefig(str(overview_path), dpi=160)
    plt.close(fig)

    # 2. Render High-DPI Zoom Context PNG (Target Red + Nearby Text Blue + Nearby Blocks Amber)
    fig2, ax2 = plt.subplots(figsize=(10, 7.5), dpi=200)
    fig2.patch.set_facecolor("#FFFFFF")
    ax2.set_facecolor("#FFFFFF")
    for bd in pdf_backdrops:
        ax2.imshow(bd["rgb"], extent=bd["extent"], origin="upper", alpha=0.30, zorder=1)
    if bg_lines:
        ax2.add_collection(LineCollection(bg_lines, colors="#475569", linewidths=0.65, alpha=0.20, zorder=2))
    for poly in fg_polys[:500]:
        if poly.area > 0.45 * max(single_page_area, 1e-6):
            continue
        if poly.intersects(z_box_geom):
            _add_shapely_poly_patch(ax2, poly, facecolor="#FF1E1E", edgecolor="none", alpha=0.25, zorder=3)
    if fg_lines:
        ax2.add_collection(LineCollection(fg_lines, colors="#FF1E1E", linewidths=2.2, alpha=0.98, zorder=4))
    if fg_points:
        px = [p[0] for p in fg_points if zoom_bbox[0] <= p[0] <= zoom_bbox[2] and zoom_bbox[1] <= p[1] <= zoom_bbox[3]]
        py = [p[1] for p in fg_points if zoom_bbox[0] <= p[0] <= zoom_bbox[2] and zoom_bbox[1] <= p[1] <= zoom_bbox[3]]
        if px:
            ax2.scatter(px, py, c="#FF1E1E", s=55, marker="o", zorder=5, label=f"Target ({safe_layer_lbl})")

    # Nearby blocks in amber
    if other_brefs_in_zoom:
        bx = [b[0] for b in other_brefs_in_zoom[:40]]
        by = [b[1] for b in other_brefs_in_zoom[:40]]
        ax2.scatter(bx, by, c="#D97706", s=45, marker="s", alpha=0.85, zorder=5, label="Adjacent Blocks")

    # Nearby texts in dark blue
    texts_in_zoom = [
        t for t in readable_texts
        if zoom_bbox[0] <= t.x <= zoom_bbox[2] and zoom_bbox[1] <= t.y <= zoom_bbox[3]
    ][:28]
    for te in texts_in_zoom:
        lbl = _sanitize_mpl_text(te.text.replace("\n", " "))[:32]
        if not lbl:
            continue
        ax2.annotate(
            lbl,
            (te.x, te.y),
            fontsize=7.5,
            color="#0044CC",
            fontweight="bold",
            bbox={"boxstyle": "round,pad=0.15", "fc": "#EFF6FF", "ec": "#93C5FD", "alpha": 0.88},
            zorder=6,
            parse_math=False,
        )

    ax2.set_xlim(zoom_bbox[0], zoom_bbox[2])
    ax2.set_ylim(zoom_bbox[1], zoom_bbox[3])
    ax2.set_aspect("equal", adjustable="box")
    ax2.set_title(
        f"Zoomed Proximity Context: '{safe_layer_lbl}' (Red=Target, Blue=Text, Amber=Blocks)",
        fontsize=10,
        fontweight="bold",
        parse_math=False,
    )
    ax2.grid(True, linestyle=":", alpha=0.3)
    fig2.tight_layout()
    fig2.savefig(str(zoom_path), dpi=200)
    plt.close(fig2)

    return {
        "layer": target_layer,
        "overview_image": str(overview_path),
        "zoom_context_image": str(zoom_path),
        "zoom_bbox": zoom_bbox,
        "target_entity_count": len(fg_geoms),
        "nearby_texts": nearby_texts_info,
        "nearby_blocks_in_cluster": nearby_blocks,
    }


def _collect_foreground_geom(
    geom: Any,
    fg_lines: list[list[tuple[float, float]]],
    fg_polys: list[tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]],
    fg_pts: list[tuple[float, float]],
    unit_scale_to_m: float,
) -> None:
    if geom is None or geom.is_empty:
        return
    gtype = geom.geom_type
    if gtype == "Point":
        px, py = float(geom.x) * unit_scale_to_m, float(geom.y) * unit_scale_to_m
        if math.isfinite(px) and math.isfinite(py):
            fg_pts.append((px, py))
        return
    seqs = [
        [(x * unit_scale_to_m, y * unit_scale_to_m) for x, y in seq]
        for seq in _iter_xy_lines(geom)
    ]
    fg_lines.extend(seqs)
    if gtype == "Polygon":
        ext = [(float(x) * unit_scale_to_m, float(y) * unit_scale_to_m) for x, y in geom.exterior.coords]
        holes = [
            [(float(x) * unit_scale_to_m, float(y) * unit_scale_to_m) for x, y in interior.coords]
            for interior in geom.interiors
        ]
        fg_polys.append((ext, holes))
    elif gtype == "MultiPolygon":
        for poly in geom.geoms:
            ext = [(float(x) * unit_scale_to_m, float(y) * unit_scale_to_m) for x, y in poly.exterior.coords]
            holes = [
                [(float(x) * unit_scale_to_m, float(y) * unit_scale_to_m) for x, y in interior.coords]
                for interior in poly.interiors
            ]
            fg_polys.append((ext, holes))
    elif gtype == "GeometryCollection":
        for sub in geom.geoms:
            if sub.geom_type in ("Polygon", "MultiPolygon", "Point"):
                _collect_foreground_geom(sub, fg_lines, fg_polys, fg_pts, unit_scale_to_m)


def _place_non_overlapping_annotation(
    ax: Any,
    ax_x: float,
    ax_y: float,
    text_s: str,
    *,
    xlim: tuple[float, float],
    ylim: tuple[float, float],
    placed_boxes: list[tuple[float, float, float, float]],
    pref_dx: float = 0.0,
    pref_dy: float = 0.0,
    ha: str = "center",
    va: str = "center",
    fg_color: str,
    fc_color: str,
    ec_color: str,
    alpha: float = 0.90,
    renderer: Any = None,
    ax_bb: Any = None,
) -> None:
    """Exact display-pixel-space zero-collision annotation placer (TRIZ Agg Renderer + Spiral + Perimeter Rails).

    Solves narrow-portrait aspect squeeze and dense mounting-bracket pile-ups by measuring true rendered text
    dimensions in display pixels rather than data-fraction guesses.
    """
    text_s = _sanitize_mpl_text(text_s)
    if not text_s or not (math.isfinite(ax_x) and math.isfinite(ax_y)):
        return
    xlim_lo, xlim_hi = xlim
    ylim_lo, ylim_hi = ylim
    span_x = max(1e-3, xlim_hi - xlim_lo)
    span_y = max(1e-3, ylim_hi - ylim_lo)

    # Measure true pixel dimensions when Agg renderer is available (guaranteed accurate under equal aspect!)
    if renderer is not None and ax_bb is not None:
        from matplotlib.font_manager import FontProperties

        fp = FontProperties(size=6.8, weight="bold")
        try:
            tw_px, th_px, _ = renderer.get_text_width_height_descent(text_s, fp, ismath=False)
        except Exception:
            tw_px, th_px = max(36.0, len(text_s) * 5.2), 12.0
        bw_px = float(tw_px) + 12.0
        bh_px = float(th_px) + 8.0
        pad_px = 5.0
        ax_px_x0, ax_px_y0, ax_px_x1, ax_px_y1 = float(ax_bb.x0), float(ax_bb.y0), float(ax_bb.x1), float(ax_bb.y1)
        max_avail_w = max(60.0, (ax_px_x1 - ax_px_x0) - 16.0)
        if bw_px > max_avail_w and len(text_s) > 14:
            ratio = max_avail_w / max(bw_px, 1.0)
            trim_n = max(12, int(len(text_s) * ratio) - 2)
            text_s = text_s[:trim_n].rstrip() + ".."
            try:
                tw_px, th_px, _ = renderer.get_text_width_height_descent(text_s, fp, ismath=False)
            except Exception:
                tw_px = max(36.0, len(text_s) * 5.2)
            bw_px = float(tw_px) + 12.0
        px_a, py_a = ax.transData.transform((ax_x, ax_y))
        px_p, py_p = ax.transData.transform((ax_x + pref_dx, ax_y + pref_dy))
        pdx_px, pdy_px = float(px_p - px_a), float(py_p - py_a)

        def _box_px(lx_px: float, ly_px: float, b_ha: str, b_va: str) -> tuple[float, float, float, float]:
            if b_ha == "left":
                bx0, bx1 = lx_px, lx_px + bw_px
            elif b_ha == "right":
                bx0, bx1 = lx_px - bw_px, lx_px
            else:
                bx0, bx1 = lx_px - bw_px * 0.5, lx_px + bw_px * 0.5
            if b_va == "bottom":
                by0, by1 = ly_px, ly_px + bh_px
            elif b_va == "top":
                by0, by1 = ly_px - bh_px, ly_px
            else:
                by0, by1 = ly_px - bh_px * 0.5, ly_px + bh_px * 0.5
            return (bx0, by0, bx1, by1)

        def _inside_px(b: tuple[float, float, float, float]) -> bool:
            return b[0] >= ax_px_x0 + 3.0 and b[2] <= ax_px_x1 - 3.0 and b[1] >= ax_px_y0 + 3.0 and b[3] <= ax_px_y1 - 3.0

        def _overlaps_px(b: tuple[float, float, float, float]) -> bool:
            return any(
                b[0] < ox1 + pad_px and b[2] > ox0 - pad_px and b[1] < oy1 + pad_px and b[3] > oy0 - pad_px
                for ox0, oy0, ox1, oy1 in placed_boxes
            )

        # Tier 1: Preferred slot + expanding 16-direction pixel-space Archimedean spiral
        cand_px: list[tuple[float, float, str, str]] = [(px_a + pdx_px, py_a + pdy_px, ha, va)]
        for r_px in (18.0, 34.0, 52.0, 74.0, 100.0, 130.0):
            # Prioritize vertical staggering along preferred direction first (ideal for horizontal CAL REFs!)
            s_dir = -1.0 if pdy_px < 0 else 1.0
            cand_px.append((px_a + pdx_px, py_a + pdy_px + s_dir * r_px, ha, va))
            cand_px.append((px_a + pdx_px, py_a + pdy_px - s_dir * r_px, ha, va))
            for k_ang in range(16):
                ang = (2.0 * math.pi * k_ang) / 16.0
                cand_px.append((px_a + r_px * math.cos(ang), py_a + r_px * math.sin(ang), "center", "center"))

        # Tier 2: Interior perimeter margin rails (TOP, BOTTOM, LEFT, RIGHT) as guaranteed collision-free spillover
        rail_y_top = ax_px_y1 - bh_px * 0.65 - 6.0
        rail_y_bot = ax_px_y0 + bh_px * 0.65 + 6.0
        rail_x_lft = ax_px_x0 + bw_px * 0.55 + 6.0
        rail_x_rgt = ax_px_x1 - bw_px * 0.55 - 6.0
        for step_k in range(12):
            off = (step_k // 2) * (bh_px + pad_px + 2.0) * (1 if step_k % 2 == 0 else -1)
            cand_px.append((rail_x_rgt, min(rail_y_top, max(rail_y_bot, py_a + off)), "center", "center"))
            cand_px.append((rail_x_lft, min(rail_y_top, max(rail_y_bot, py_a + off)), "center", "center"))
            off_x = (step_k // 2) * (bw_px * 0.6 + pad_px) * (1 if step_k % 2 == 0 else -1)
            cand_px.append((min(rail_x_rgt, max(rail_x_lft, px_a + off_x)), rail_y_top, "center", "center"))
            cand_px.append((min(rail_x_rgt, max(rail_x_lft, px_a + off_x)), rail_y_bot, "center", "center"))

        chosen_px: tuple[float, float, str, str] | None = None
        chosen_b: tuple[float, float, float, float] | None = None
        for lx, ly, cha, cva in cand_px:
            cb = _box_px(lx, ly, cha, cva)
            if _inside_px(cb) and not _overlaps_px(cb):
                chosen_px = (lx, ly, cha, cva)
                chosen_b = cb
                break
        if chosen_px is None or chosen_b is None:
            # All local + rail slots saturated; skip overlapping clutter badge rather than piling text on top of text!
            return
        placed_boxes.append(chosen_b)
        lx_data, ly_data = ax.transData.inverted().transform((chosen_px[0], chosen_px[1]))
        moved_px = math.hypot(chosen_px[0] - px_a, chosen_px[1] - py_a) > 10.0
        ax.annotate(
            text_s,
            xy=(ax_x, ax_y),
            xytext=(float(lx_data), float(ly_data)),
            ha=chosen_px[2],
            va=chosen_px[3],
            fontsize=6.8,
            color=fg_color,
            fontweight="bold",
            bbox={"boxstyle": "round,pad=0.15", "fc": fc_color, "ec": ec_color, "alpha": alpha},
            arrowprops={"arrowstyle": "-", "color": ec_color, "lw": 0.75, "alpha": 0.80} if moved_px else None,
            zorder=7,
            parse_math=False,
        )
        return

    # Fallback when called without Agg renderer
    def _est_box(lx: float, ly: float, b_ha: str, b_va: str) -> tuple[float, float, float, float]:
        bw_d = max(span_x * 0.055, len(text_s) * 0.0086 * span_x)
        bh_d = span_y * 0.042
        if b_ha == "left":
            bx0, bx1 = lx, lx + bw_d
        elif b_ha == "right":
            bx0, bx1 = lx - bw_d, lx
        else:
            bx0, bx1 = lx - bw_d * 0.5, lx + bw_d * 0.5
        if b_va == "bottom":
            by0, by1 = ly, ly + bh_d
        elif b_va == "top":
            by0, by1 = ly - bh_d, ly
        else:
            by0, by1 = ly - bh_d * 0.5, ly + bh_d * 0.5
        return (bx0, by0, bx1, by1)

    def _overlaps(cand_b: tuple[float, float, float, float]) -> bool:
        px0, py0, px1, py1 = cand_b
        pad_x = span_x * 0.008
        pad_y = span_y * 0.008
        return any(
            px0 < ox1 + pad_x and px1 > ox0 - pad_x and py0 < oy1 + pad_y and py1 > oy0 - pad_y
            for ox0, oy0, ox1, oy1 in placed_boxes
        )

    step_x = span_x * 0.065
    step_y = span_y * 0.055
    candidates: list[tuple[float, float, str, str]] = [
        (ax_x + pref_dx, ax_y + pref_dy, ha, va),
        (ax_x + pref_dx, ax_y + pref_dy + step_y, ha, va),
        (ax_x + pref_dx, ax_y + pref_dy - step_y, ha, va),
        (ax_x + pref_dx + step_x, ax_y + pref_dy, "left" if pref_dx >= 0 else ha, va),
        (ax_x + pref_dx - step_x, ax_y + pref_dy, "right" if pref_dx <= 0 else ha, va),
    ]
    chosen = candidates[0]
    chosen_box = _est_box(chosen[0], chosen[1], chosen[2], chosen[3])
    for cx_c, cy_c, cha, cva in candidates:
        cb = _est_box(cx_c, cy_c, cha, cva)
        if cb[0] < xlim_lo or cb[2] > xlim_hi or cb[1] < ylim_lo or cb[3] > ylim_hi:
            continue
        if not _overlaps(cb):
            chosen = (cx_c, cy_c, cha, cva)
            chosen_box = cb
            break
    placed_boxes.append(chosen_box)
    moved = abs(chosen[0] - ax_x) > span_x * 0.025 or abs(chosen[1] - ax_y) > span_y * 0.025
    ax.annotate(
        text_s,
        xy=(ax_x, ax_y),
        xytext=(chosen[0], chosen[1]),
        ha=chosen[2],
        va=chosen[3],
        fontsize=6.8,
        color=fg_color,
        fontweight="bold",
        bbox={"boxstyle": "round,pad=0.15", "fc": fc_color, "ec": ec_color, "alpha": alpha},
        arrowprops={"arrowstyle": "-", "color": ec_color, "lw": 0.7, "alpha": 0.75} if moved else None,
        zorder=7,
        parse_math=False,
    )


def render_dxf_quantity_proofs(
    all_items: Sequence[ExtractedGeomItem],
    groups: list[QTOGroupSummary],
    ledger_rows: list[QTOEntityRow],
    unit_scale_to_m: float,
    out_dir: Path,
    proof_mode: VisualProofMode = "embedded_summary",
    deducted_geoms_by_group: dict[str, list[Any]] | None = None,
    measured_geoms_by_group: dict[str, list[Any]] | None = None,
    license_info: LicenseInfo | None = None,
    pdf_backdrop_pages: list[dict[str, Any]] | None = None,
    calibration_anchors: list[dict[str, Any]] | None = None,
) -> None:
    """Generates annotated visual proof PNGs per QTO group showing exact measured CAD/PDF entities & calibration bar."""
    active_license = license_info if license_info is not None else resolve_active_license()
    out_dir.mkdir(parents=True, exist_ok=True)
    bg_lines_m: list[list[tuple[float, float]]] = []
    all_bounds_m: list[tuple[float, float, float, float]] = []

    item_by_handle: dict[str, list[ExtractedGeomItem]] = {}
    geom_item_by_handle: dict[str, list[ExtractedGeomItem]] = {}
    bref_item_by_handle: dict[str, list[ExtractedGeomItem]] = {}
    line_items_by_layer: dict[str, list[ExtractedGeomItem]] = {}
    for it in all_items:
        if it.geom is None or it.geom.is_empty:
            continue
        item_by_handle.setdefault(it.root_handle, []).append(it)
        if it.geom_kind == "block_ref":
            bref_item_by_handle.setdefault(it.handle, []).append(it)
            bref_item_by_handle.setdefault(it.root_handle, []).append(it)
        else:
            geom_item_by_handle.setdefault(it.root_handle, []).append(it)
            if it.geom_kind in ("curve_or_line", "open_poly", "closed_poly"):
                line_items_by_layer.setdefault(it.layer, []).append(it)
        seqs = [
            [(x * unit_scale_to_m, y * unit_scale_to_m) for x, y in seq]
            for seq in _iter_xy_lines(it.geom)
        ]
        bg_lines_m.extend(seqs)
        b = it.geom.bounds
        b_m = (b[0] * unit_scale_to_m, b[1] * unit_scale_to_m, b[2] * unit_scale_to_m, b[3] * unit_scale_to_m)
        if _is_finite_bbox(b_m):
            all_bounds_m.append(b_m)

    if not all_bounds_m:
        return

    c_bbox = [
        min(b[0] for b in all_bounds_m),
        min(b[1] for b in all_bounds_m),
        max(b[2] for b in all_bounds_m),
        max(b[3] for b in all_bounds_m),
    ]

    rows_by_group: dict[str, list[QTOEntityRow]] = {}
    for r in ledger_rows:
        rows_by_group.setdefault(r.group_key, []).append(r)

    for grp in groups:
        g_rows = rows_by_group.get(grp.group_key, [])
        if not g_rows:
            continue

        fg_lines: list[list[tuple[float, float]]] = []
        fg_polys: list[tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]] = []
        fg_pts: list[tuple[float, float]] = []
        callouts: list[tuple[float, float, str]] = []
        g_bounds: list[list[float]] = []

        explicit_geoms = (
            measured_geoms_by_group.get(grp.group_key)
            if measured_geoms_by_group is not None
            else None
        )
        if explicit_geoms:
            for mg in explicit_geoms:
                _collect_foreground_geom(mg, fg_lines, fg_polys, fg_pts, unit_scale_to_m)

        seen_fallback_ids: set[int] = set()
        for r_idx, r in enumerate(g_rows):
            if _is_finite_bbox(r.bbox_m):
                rb = [float(v) for v in r.bbox_m]
                g_bounds.append(rb)
                cx = (rb[0] + rb[2]) * 0.5
                cy = (rb[1] + rb[3]) * 0.5
                # For polygons with interior holes (roundabouts, courtyards, voided slabs), anchor the callout
                # at representative_point() on the solid surface instead of floating inside the empty hole!
                rep_src: Any = None
                if explicit_geoms and r_idx < len(explicit_geoms):
                    cand_g = explicit_geoms[r_idx]
                    if cand_g is not None and not cand_g.is_empty and getattr(cand_g, "geom_type", "") in ("Polygon", "MultiPolygon"):
                        has_holes = (
                            bool(getattr(cand_g, "interiors", None))
                            if cand_g.geom_type == "Polygon"
                            else any(bool(getattr(p, "interiors", None)) for p in getattr(cand_g, "geoms", ()))
                        )
                        if has_holes:
                            rep_src = cand_g
                if rep_src is not None:
                    try:
                        rp = rep_src.representative_point()
                        if math.isfinite(float(rp.x)) and math.isfinite(float(rp.y)):
                            cx = float(rp.x) * unit_scale_to_m
                            cy = float(rp.y) * unit_scale_to_m
                    except Exception:
                        pass
                if r.measurement_mode in ("paired_centerline_length", "vertical_wall_area") or "," in r.entity_handle_or_id:
                    lbl_txt = (
                        f"{r.layer_or_class}: L={r.length_m:.2f} m, Net={r.net_qty:.2f} {r.unit}"
                        if r.length_m > 0
                        else f"{r.layer_or_class} ({r.net_qty:.2f} {r.unit})"
                    )
                else:
                    h_clean = r.entity_handle_or_id.lstrip("#")
                    lbl_txt = f"#{h_clean} ({r.net_qty:.2f} {r.unit})"
                callouts.append((cx, cy, _sanitize_mpl_text(lbl_txt)))

            if explicit_geoms:
                continue

            # Standalone fallback when measured_geoms_by_group is not passed:
            # match all wall/dedup segments on the layer or every comma-separated handle (never just [0]).
            matched_items: list[ExtractedGeomItem] = []
            if (
                r.measurement_mode in ("paired_centerline_length", "vertical_wall_area")
                or r.entity_type in ("PAIRED_WALL_CENTERLINE", "WALL_ELEVATION_EXTRUSION", "DEDUP_SEGMENT")
            ):
                matched_items = line_items_by_layer.get(r.layer_or_class, [])
            elif r.measurement_mode in ("block_count", "electrical_device_drop", "electrical_section_riser"):
                for raw_h in r.entity_handle_or_id.split(","):
                    h_key = raw_h.strip().lstrip("#")
                    if h_key:
                        matched_items.extend(
                            bref_item_by_handle.get(h_key) or geom_item_by_handle.get(h_key) or item_by_handle.get(h_key, [])
                        )
            else:
                for raw_h in r.entity_handle_or_id.split(","):
                    h_key = raw_h.strip().lstrip("#")
                    if h_key:
                        matched_items.extend(
                            geom_item_by_handle.get(h_key) or item_by_handle.get(h_key, [])
                        )

            for mit in matched_items:
                obj_id = id(mit)
                if obj_id in seen_fallback_ids:
                    continue
                seen_fallback_ids.add(obj_id)
                _collect_foreground_geom(mit.geom, fg_lines, fg_polys, fg_pts, unit_scale_to_m)

        safe_g = _safe_filename(grp.group_key)
        proof_file = out_dir / f"proof_{safe_g}.png"

        # Adapt canvas aspect ratio for extreme-aspect civil corridors (e.g. 1500m highway strip)
        # so elongated geometry is framed cleanly instead of squashed into a 3% hairline.
        raw_aspect = 1.0
        if g_bounds:
            _gx0 = min(b[0] for b in g_bounds)
            _gy0 = min(b[1] for b in g_bounds)
            _gx1 = max(b[2] for b in g_bounds)
            _gy1 = max(b[3] for b in g_bounds)
            raw_aspect = max(1.0, _gx1 - _gx0) / max(1.0, _gy1 - _gy0)
        is_wide_corridor = raw_aspect > 4.0
        is_tall_corridor = raw_aspect < 0.25
        if is_wide_corridor:
            fig_size = (14.0, 4.4)
        elif is_tall_corridor:
            fig_size = (7.2, 10.2)
        else:
            fig_size = (9.5, 6.8)

        fig, ax = plt.subplots(figsize=fig_size, dpi=180)
        fig.patch.set_facecolor("#FFFFFF")
        ax.set_facecolor("#FFFFFF")

        if pdf_backdrop_pages:
            for bd in pdf_backdrop_pages:
                ex = bd["extent_raw"]
                ax.imshow(
                    bd["rgb"],
                    extent=[ex[0] * unit_scale_to_m, ex[1] * unit_scale_to_m, ex[2] * unit_scale_to_m, ex[3] * unit_scale_to_m],
                    origin="upper",
                    alpha=0.28,
                    zorder=1,
                )
        if bg_lines_m:
            ax.add_collection(LineCollection(bg_lines_m, colors="#64748B", linewidths=0.45, alpha=0.16, zorder=2))
        for ext_ring, hole_rings in fg_polys[:400]:
            _add_polygon_patch(ax, ext_ring, hole_rings, facecolor="#059669", edgecolor="none", alpha=0.22, zorder=3)
        if fg_lines:
            ax.add_collection(LineCollection(fg_lines, colors="#DC2626", linewidths=2.0, alpha=0.95, zorder=4))
        if fg_pts:
            ax.scatter(
                [p[0] for p in fg_pts],
                [p[1] for p in fg_pts],
                c="#DC2626",
                edgecolors="#991B1B",
                linewidths=0.9,
                s=64,
                marker="o",
                zorder=6,
            )

        # Deducted openings & overlapping polygon joint zones highlight in orange
        if deducted_geoms_by_group and grp.group_key in deducted_geoms_by_group:
            ded_pts = []
            for dg in deducted_geoms_by_group[grp.group_key]:
                if dg is None or dg.is_empty:
                    continue
                if dg.geom_type in ("Polygon", "MultiPolygon"):
                    _add_shapely_poly_patch(
                        ax,
                        dg,
                        scale=unit_scale_to_m,
                        facecolor="#F97316",
                        edgecolor="#EA580C",
                        alpha=0.45,
                        linewidth=1.1,
                        zorder=5,
                    )
                else:
                    c = dg.centroid
                    if math.isfinite(c.x) and math.isfinite(c.y):
                        ded_pts.append((c.x * unit_scale_to_m, c.y * unit_scale_to_m))
            if ded_pts:
                ax.scatter([p[0] for p in ded_pts], [p[1] for p in ded_pts], c="#EA580C", s=55, marker="x", linewidths=1.8, zorder=6)

        # Compute group centroid + plot extents BEFORE placing annotations so CAL REF & callout labels never collide
        if g_bounds:
            draw_cx = (min(b[0] for b in g_bounds) + max(b[2] for b in g_bounds)) * 0.5
            draw_cy = (min(b[1] for b in g_bounds) + max(b[3] for b in g_bounds)) * 0.5
        else:
            draw_cx = (c_bbox[0] + c_bbox[2]) * 0.5
            draw_cy = (c_bbox[1] + c_bbox[3]) * 0.5

        # Only include CAL REF anchors in zoom bounds if they are spatially near the target geometry (<= 2.2x target span)!
        # Prevents distant CAL REF anchors from zooming out 4x and shooting 50m leader lines!
        geom_bounds_only = list(g_bounds)
        if geom_bounds_only:
            t_gx0 = min(b[0] for b in geom_bounds_only)
            t_gy0 = min(b[1] for b in geom_bounds_only)
            t_gx1 = max(b[2] for b in geom_bounds_only)
            t_gy1 = max(b[3] for b in geom_bounds_only)
            t_span = max(3.0, t_gx1 - t_gx0, t_gy1 - t_gy0)
        else:
            t_gx0, t_gy0, t_gx1, t_gy1 = c_bbox[0], c_bbox[1], c_bbox[2], c_bbox[3]
            t_span = max(3.0, t_gx1 - t_gx0, t_gy1 - t_gy0)

        cal_items_to_label: list[tuple[float, float, str, bool, float, float]] = []
        offscreen_cal_badges: list[str] = []
        if calibration_anchors:
            for anc in calibration_anchors[:2]:
                p1 = anc.get("p1_mm")
                p2 = anc.get("p2_mm")
                if isinstance(p1, list) and len(p1) == 2 and isinstance(p2, list) and len(p2) == 2:
                    ax1_m, ay1_m = float(p1[0]) * unit_scale_to_m, float(p1[1]) * unit_scale_to_m
                    ax2_m, ay2_m = float(p2[0]) * unit_scale_to_m, float(p2[1]) * unit_scale_to_m
                    cal_lbl = _sanitize_mpl_text(str(anc.get("label") or "CAL REF").replace("\u2014", "-").replace("|", "-"))[:68]
                    acx, acy = (ax1_m + ax2_m) * 0.5, (ay1_m + ay2_m) * 0.5
                    dist_to_target = math.hypot(
                        max(0.0, t_gx0 - acx, acx - t_gx1),
                        max(0.0, t_gy0 - acy, acy - t_gy1),
                    )
                    ax.plot([ax1_m, ax2_m], [ay1_m, ay2_m], color="#0F766E", linewidth=2.4, linestyle="-", zorder=6)
                    ax.scatter([ax1_m, ax2_m], [ay1_m, ay2_m], c="#0F766E", s=34, marker="|", linewidths=2.0, zorder=6)
                    if dist_to_target <= t_span * 1.4:
                        is_horiz = abs(ax2_m - ax1_m) >= abs(ay2_m - ay1_m)
                        cal_items_to_label.append((acx, acy, cal_lbl, is_horiz, ax1_m, ay1_m))
                        g_bounds.append([min(ax1_m, ax2_m), min(ay1_m, ay2_m), max(ax1_m, ax2_m), max(ay1_m, ay2_m)])
                    elif cal_lbl:
                        offscreen_cal_badges.append(cal_lbl)

        if g_bounds:
            gx0 = min(b[0] for b in g_bounds)
            gy0 = min(b[1] for b in g_bounds)
            gx1 = max(b[2] for b in g_bounds)
            gy1 = max(b[3] for b in g_bounds)
            gw = max(1.0, gx1 - gx0)
            gh = max(1.0, gy1 - gy0)
            pad_x_frac = 0.06 if is_wide_corridor else 0.22
            pad_y_frac = 0.45 if is_wide_corridor else 0.22
            xlim_lo, xlim_hi = gx0 - gw * pad_x_frac, gx1 + gw * (pad_x_frac + 0.02)
            ylim_lo, ylim_hi = gy0 - gh * pad_y_frac, gy1 + gh * pad_y_frac
            # Aspect-safe viewport expansion (relaxed for panoramic highway/pipeline corridors)
            s_x = xlim_hi - xlim_lo
            s_y = ylim_hi - ylim_lo
            min_aspect = 0.38 if is_tall_corridor else 0.65
            max_aspect = min(8.0, max(3.2, raw_aspect * 0.5)) if is_wide_corridor else 2.2
            if s_x / max(s_y, 1e-3) < min_aspect:
                target_sx = min_aspect * s_y
                mid_x = 0.5 * (xlim_lo + xlim_hi)
                xlim_lo, xlim_hi = mid_x - target_sx * 0.5, mid_x + target_sx * 0.5
            elif s_x / max(s_y, 1e-3) > max_aspect:
                target_sy = s_x / max_aspect
                mid_y = 0.5 * (ylim_lo + ylim_hi)
                ylim_lo, ylim_hi = mid_y - target_sy * 0.5, mid_y + target_sy * 0.5
        else:
            xlim_lo, xlim_hi = c_bbox[0], c_bbox[2]
            ylim_lo, ylim_hi = c_bbox[1], c_bbox[3]
        if xlim_hi - xlim_lo < 1e-3:
            mid_x = 0.5 * (xlim_lo + xlim_hi)
            xlim_lo, xlim_hi = mid_x - 0.5, mid_x + 0.5
        if ylim_hi - ylim_lo < 1e-3:
            mid_y = 0.5 * (ylim_lo + ylim_hi)
            ylim_lo, ylim_hi = mid_y - 0.5, mid_y + 0.5
        ax.set_xlim(xlim_lo, xlim_hi)
        ax.set_ylim(ylim_lo, ylim_hi)
        ax.set_aspect("equal", adjustable="box")
        fig.canvas.draw()
        agg_renderer = fig.canvas.get_renderer()
        ax_pixel_bb = ax.get_window_extent(agg_renderer)

        span_x = max(1e-3, xlim_hi - xlim_lo)
        span_y = max(1e-3, ylim_hi - ylim_lo)
        placed_label_boxes: list[tuple[float, float, float, float]] = []

        # Priority 1: Place CAL REF labels FIRST so entity callouts NEVER displace calibration references!
        for mx, my, cal_lbl, is_horiz, _x1, _y1 in cal_items_to_label:
            if is_horiz:
                out_sign = -1.0 if my <= draw_cy else 1.0
                _place_non_overlapping_annotation(
                    ax,
                    mx,
                    my,
                    cal_lbl,
                    xlim=(xlim_lo, xlim_hi),
                    ylim=(ylim_lo, ylim_hi),
                    placed_boxes=placed_label_boxes,
                    pref_dy=out_sign * span_y * 0.032,
                    ha="center",
                    va="top" if out_sign < 0 else "bottom",
                    fg_color="#0F766E",
                    fc_color="#F0FDFA",
                    ec_color="#0F766E",
                    alpha=0.92,
                    renderer=agg_renderer,
                    ax_bb=ax_pixel_bb,
                )
            else:
                out_sign = 1.0 if mx >= draw_cx else -1.0
                _place_non_overlapping_annotation(
                    ax,
                    mx,
                    my,
                    cal_lbl,
                    xlim=(xlim_lo, xlim_hi),
                    ylim=(ylim_lo, ylim_hi),
                    placed_boxes=placed_label_boxes,
                    pref_dx=out_sign * span_x * 0.022,
                    ha="left" if out_sign > 0 else "right",
                    va="center",
                    fg_color="#0F766E",
                    fc_color="#F0FDFA",
                    ec_color="#0F766E",
                    alpha=0.92,
                    renderer=agg_renderer,
                    ax_bb=ax_pixel_bb,
                )
        if offscreen_cal_badges and not cal_items_to_label:
            ax.text(
                0.015,
                0.982,
                _sanitize_mpl_text(f"Sheet Scale Ref: {offscreen_cal_badges[0]}"),
                transform=ax.transAxes,
                ha="left",
                va="top",
                fontsize=6.8,
                color="#0F766E",
                fontweight="bold",
                bbox={"boxstyle": "round,pad=0.2", "fc": "#F0FDFA", "ec": "#0F766E", "alpha": 0.90},
                zorder=8,
                parse_math=False,
            )

        # Priority 2: Place up to 12 spatially separated entity callouts via farthest-point sampling in pixel space!
        selected_callouts: list[tuple[float, float, str]] = []
        if callouts:
            c_pts_px = [ax.transData.transform((c[0], c[1])) for c in callouts]
            chosen_idx = [0]
            while len(chosen_idx) < min(12, len(callouts)):
                best_i = -1
                best_min_d = -1.0
                for ci_cand in range(len(callouts)):
                    if ci_cand in chosen_idx:
                        continue
                    px_c, py_c = c_pts_px[ci_cand]
                    md = min(math.hypot(px_c - c_pts_px[j][0], py_c - c_pts_px[j][1]) for j in chosen_idx)
                    if md > best_min_d:
                        best_min_d = md
                        best_i = ci_cand
                if best_i == -1 or best_min_d < 18.0:
                    break
                chosen_idx.append(best_i)
            selected_callouts = [callouts[i] for i in chosen_idx]
        is_point_group = bool(fg_pts and not fg_lines and not fg_polys)
        for cx, cy, lbl in selected_callouts:
            _place_non_overlapping_annotation(
                ax,
                cx,
                cy,
                lbl,
                xlim=(xlim_lo, xlim_hi),
                ylim=(ylim_lo, ylim_hi),
                placed_boxes=placed_label_boxes,
                pref_dy=span_y * 0.055 if is_point_group else 0.0,
                va="bottom" if is_point_group else "center",
                fg_color="#1E293B",
                fc_color="#FEF9C3",
                ec_color="#CA8A04",
                alpha=0.88,
                renderer=agg_renderer,
                ax_bb=ax_pixel_bb,
            )

        # Normalize X-axis tick labels to page-local origin (0.0 m at page left edge) on multi-page PDF proofs!
        if pdf_backdrop_pages:
            page_x0_m: float | None = None
            for bd in pdf_backdrop_pages:
                ex = bd["extent_raw"]
                bx0_m = float(ex[0]) * unit_scale_to_m
                bx1_m = float(ex[1]) * unit_scale_to_m
                if bx0_m - 0.5 <= draw_cx <= bx1_m + 0.5:
                    page_x0_m = bx0_m
                    break
            if page_x0_m is not None and page_x0_m > 1e-3:
                ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _pos, off=page_x0_m: f"{v - off:.1f}".rstrip("0").rstrip(".")))

        ax.set_aspect("equal", adjustable="box")
        ax.set_xlabel("X (m)", fontsize=8)
        ax.set_ylabel("Y (m)", fontsize=8)
        clean_title = _sanitize_mpl_text(grp.title.replace("\u2014", "-").replace("|", "-"))
        clean_unit = _sanitize_mpl_text(grp.unit)
        item_word = "item" if grp.item_count == 1 else "items"
        ax.set_title(
            f"{clean_title} - Net: {grp.net_total:,.2f} {clean_unit} ({grp.item_count} {item_word})",
            fontsize=9.5,
            fontweight="bold",
            parse_math=False,
        )
        ax.grid(True, linestyle=":", alpha=0.28)
        png_meta = _apply_proof_attribution(fig, active_license, group_key=grp.group_key)
        fig.savefig(str(proof_file), dpi=180, metadata=png_meta)
        plt.close(fig)

        rel_p = proof_file.name
        grp.proof_images = [str(proof_file.resolve())]
        for r in g_rows:
            r.proof_image_rel = rel_p

        # Optional Per-Zone high-res crops when requested
        if proof_mode == "per_zone_crops" and len(g_rows) >= 4 and g_bounds:
            by_grid: dict[str, list[QTOEntityRow]] = {}
            for r in g_rows:
                by_grid.setdefault(r.grid_ref or r.room_ref or "Main", []).append(r)
            if len(by_grid) > 1:
                for z_idx, (z_name, z_rows) in enumerate(list(by_grid.items())[:6], start=1):
                    zb = [[float(v) for v in r.bbox_m] for r in z_rows if _is_finite_bbox(r.bbox_m)]
                    if not zb:
                        continue
                    z_file = out_dir / f"proof_{safe_g}_zone_{z_idx}.png"
                    figz, axz = plt.subplots(figsize=(7.5, 5.5), dpi=180)
                    if bg_lines_m:
                        axz.add_collection(LineCollection(bg_lines_m, colors="#64748B", linewidths=0.5, alpha=0.18))
                    for ext_ring, hole_rings in fg_polys[:400]:
                        _add_polygon_patch(axz, ext_ring, hole_rings, facecolor="#059669", edgecolor="none", alpha=0.22, zorder=3)
                    if fg_lines:
                        axz.add_collection(LineCollection(fg_lines, colors="#DC2626", linewidths=2.2, alpha=0.98, zorder=4))
                    if fg_pts:
                        axz.scatter([p[0] for p in fg_pts], [p[1] for p in fg_pts], c="#DC2626", s=42, marker="o", zorder=5)
                    for r in z_rows[:12]:
                        if _is_finite_bbox(r.bbox_m):
                            axz.annotate(
                                _sanitize_mpl_text(f"#{r.entity_handle_or_id.lstrip('#')}: {r.net_qty:.2f} {r.unit}"),
                                ((float(r.bbox_m[0]) + float(r.bbox_m[2])) * 0.5, (float(r.bbox_m[1]) + float(r.bbox_m[3])) * 0.5),
                                fontsize=7,
                                bbox={"boxstyle": "round,pad=0.15", "fc": "#FEF9C3", "ec": "#CA8A04", "alpha": 0.9},
                                parse_math=False,
                            )
                    zx0, zy0 = min(b[0] for b in zb), min(b[1] for b in zb)
                    zx1, zy1 = max(b[2] for b in zb), max(b[3] for b in zb)
                    zw, zh = max(0.8, zx1 - zx0), max(0.8, zy1 - zy0)
                    axz.set_xlim(zx0 - zw * 0.25, zx1 + zw * 0.25)
                    axz.set_ylim(zy0 - zh * 0.25, zy1 + zh * 0.25)
                    axz.set_aspect("equal", adjustable="datalim")
                    axz.set_title(
                        f"{clean_title} - Zone: {_sanitize_mpl_text(z_name)}",
                        fontsize=9,
                        fontweight="bold",
                        parse_math=False,
                    )
                    z_meta = _apply_proof_attribution(figz, active_license, group_key=f"{grp.group_key}:{z_name}")
                    figz.savefig(str(z_file), dpi=180, metadata=z_meta)
                    plt.close(figz)
                    grp.proof_images.append(str(z_file.resolve()))
                    for r in z_rows:
                        r.proof_image_rel = z_file.name


def render_ifc_quantity_proofs(
    all_elements: Sequence[ExtractedIFCElement],
    groups: list[QTOGroupSummary],
    ledger_rows: list[QTOEntityRow],
    out_dir: Path,
    license_info: LicenseInfo | None = None,
) -> None:
    """Generates dual 2D Plan Footprint + 3D Isometric Wireframe visual proof PNGs for IFC BIM QTO groups."""
    active_license = license_info if license_info is not None else resolve_active_license()
    out_dir.mkdir(parents=True, exist_ok=True)
    el_by_gid = {el.global_id: el for el in all_elements if el.has_geometry}
    if not el_by_gid:
        return

    bg_boxes_2d: list[list[tuple[float, float]]] = []
    for el in el_by_gid.values():
        if len(el.verts_2d) >= 3:
            ring = list(el.verts_2d) + [el.verts_2d[0]]
            bg_boxes_2d.append(ring)

    rows_by_group: dict[str, list[QTOEntityRow]] = {}
    for r in ledger_rows:
        rows_by_group.setdefault(r.group_key, []).append(r)

    for grp in groups:
        g_rows = rows_by_group.get(grp.group_key, [])
        if not g_rows:
            continue
        target_els = [el_by_gid[r.entity_handle_or_id] for r in g_rows if r.entity_handle_or_id in el_by_gid]
        if not target_els:
            continue

        safe_g = _safe_filename(grp.group_key)
        proof_file = out_dir / f"proof_ifc_{safe_g}.png"

        fig = plt.figure(figsize=(11, 5.2), dpi=170)
        fig.patch.set_facecolor("#FFFFFF")

        # Left Panel: 2D Plan Cut
        ax1 = fig.add_subplot(1, 2, 1)
        if bg_boxes_2d:
            ax1.add_collection(LineCollection(bg_boxes_2d, colors="#64748B", linewidths=0.5, alpha=0.18))
        fg_2d = [list(el.verts_2d) + [el.verts_2d[0]] for el in target_els if len(el.verts_2d) >= 3]
        for ring in fg_2d[:300]:
            ax1.fill([p[0] for p in ring], [p[1] for p in ring], facecolor="#DC2626", alpha=0.30)
        if fg_2d:
            ax1.add_collection(LineCollection(fg_2d, colors="#DC2626", linewidths=1.8, alpha=0.95))

        step = max(1, len(target_els) // 8)
        for el in target_els[::step][:8]:
            cx = (el.bbox_3d_m[0] + el.bbox_3d_m[3]) * 0.5
            cy = (el.bbox_3d_m[1] + el.bbox_3d_m[4]) * 0.5
            ax1.annotate(
                el.global_id[:8],
                (cx, cy),
                fontsize=6.5,
                bbox={"boxstyle": "round,pad=0.12", "fc": "#FEF9C3", "ec": "#CA8A04", "alpha": 0.88},
            )
        ax1.set_aspect("equal", adjustable="datalim")
        ax1.set_title(f"2D Plan Projection ({_sanitize_mpl_text(grp.location_storey)})", fontsize=9, fontweight="bold", parse_math=False)
        ax1.set_xlabel("X (m)", fontsize=8)
        ax1.set_ylabel("Y (m)", fontsize=8)
        ax1.grid(True, linestyle=":", alpha=0.25)

        # Right Panel: 3D Isometric Element Box Highlight
        ax2 = fig.add_subplot(1, 2, 2, projection="3d")
        # Plot subtle context bounding corners
        all_v = list(el_by_gid.values())
        ax2.scatter(
            [(e.bbox_3d_m[0] + e.bbox_3d_m[3]) * 0.5 for e in all_v[::max(1, len(all_v)//250)]],
            [(e.bbox_3d_m[1] + e.bbox_3d_m[4]) * 0.5 for e in all_v[::max(1, len(all_v)//250)]],
            [(e.bbox_3d_m[2] + e.bbox_3d_m[5]) * 0.5 for e in all_v[::max(1, len(all_v)//250)]],
            c="#94A3B8",
            s=4,
            alpha=0.18,
        )
        for el in target_els[:180]:
            x0, y0, z0, x1, y1, z1 = el.bbox_3d_m
            edges = [
                [(x0, y0, z0), (x1, y0, z0)], [(x1, y0, z0), (x1, y1, z0)],
                [(x1, y1, z0), (x0, y1, z0)], [(x0, y1, z0), (x0, y0, z0)],
                [(x0, y0, z1), (x1, y0, z1)], [(x1, y0, z1), (x1, y1, z1)],
                [(x1, y1, z1), (x0, y1, z1)], [(x0, y1, z1), (x0, y0, z1)],
                [(x0, y0, z0), (x0, y0, z1)], [(x1, y0, z0), (x1, y0, z1)],
                [(x1, y1, z0), (x1, y1, z1)], [(x0, y1, z0), (x0, y1, z1)],
            ]
            for p_a, p_b in edges:
                ax2.plot([p_a[0], p_b[0]], [p_a[1], p_b[1]], [p_a[2], p_b[2]], color="#DC2626", linewidth=0.9, alpha=0.85)

        ax2.set_title("3D Spatial BIM Locator", fontsize=9, fontweight="bold")
        ax2.tick_params(labelsize=6.5)

        clean_title = _sanitize_mpl_text(grp.title.replace("\u2014", "-").replace("|", "-"))
        clean_unit = _sanitize_mpl_text(grp.unit)
        fig.suptitle(
            f"{clean_title} - Net: {grp.net_total:,.2f} {clean_unit} ({grp.item_count} elements)",
            fontsize=10,
            fontweight="bold",
            parse_math=False,
        )
        png_meta = _apply_proof_attribution(fig, active_license, group_key=grp.group_key)
        fig.savefig(str(proof_file), dpi=170, metadata=png_meta)
        plt.close(fig)

        grp.proof_images = [str(proof_file.resolve())]
        for r in g_rows:
            r.proof_image_rel = proof_file.name


QA_FLAG_PALETTE: dict[str, dict[str, str]] = {
    "UNMATCHED_PLAN_CIRCUIT": {
        "color": "#DC2626",
        "fill": "#FEF2F2",
        "marker": "X",
        "label": "Unmatched Plan Circuit",
        "slug": "unmatched_plan_circuit",
    },
    "UNLINKED_CIRCUIT_TO_DB": {
        "color": "#EA580C",
        "fill": "#FFF7ED",
        "marker": "P",
        "label": "Unlinked Circuit (No DB)",
        "slug": "unlinked_circuit_to_db",
    },
    "AMBIGUOUS_CIRCUIT_ASSIGNMENT": {
        "color": "#B45309",
        "fill": "#FEF3C7",
        "marker": "H",
        "label": "Ambiguous Circuit / Shared Trunk",
        "slug": "ambiguous_circuit_assignment",
    },
    "MISSING_PLAN_CIRCUIT": {
        "color": "#7C3AED",
        "fill": "#F5F3FF",
        "marker": "D",
        "label": "Missing Plan Circuit (In DB)",
        "slug": "missing_plan_circuit",
    },
    "CIRCUIT_POINT_COUNT_MISMATCH": {
        "color": "#D97706",
        "fill": "#FFFBEB",
        "marker": "s",
        "label": "Circuit Point Count Mismatch",
        "slug": "circuit_point_count_mismatch",
    },
    "UNASSIGNED_SYMBOL": {
        "color": "#DB2777",
        "fill": "#FDF2F8",
        "marker": "^",
        "label": "Unassigned Symbol",
        "slug": "unassigned_symbol",
    },
    "INCOMPLETE_OR_ESTIMATED_ROUTE": {
        "color": "#0284C7",
        "fill": "#F0F9FF",
        "marker": "o",
        "label": "Incomplete Route / Homerun Not Drawn",
        "slug": "incomplete_or_estimated_route",
    },
    "SYSTEM_TYPE_MIXING": {
        "color": "#881337",
        "fill": "#FFF1F2",
        "marker": "*",
        "label": "System Type Mixing (N/E/CBS)",
        "slug": "system_type_mixing",
    },
    "DB_SCHEDULE_UNEXTRACTED": {
        "color": "#475569",
        "fill": "#F8FAFC",
        "marker": "v",
        "label": "DB Schedule Unextracted",
        "slug": "db_schedule_unextracted",
    },
}


def render_electrical_qa_proofs(
    *,
    all_items: Sequence[ExtractedGeomItem],
    qa_report: dict[str, Any],
    flag_geoms_by_id: dict[str, list[Any]],
    unit_scale_to_m: float,
    out_dir: Path,
    license_info: LicenseInfo | None = None,
    pdf_backdrop_pages: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Renders color-coded visual QA proof overlays for all 5 bidirectional Plan-vs-DB electrical audit classes."""
    flags = [f for f in (qa_report.get("flags") or []) if isinstance(f, dict)]
    if not flags:
        return []

    active_license = license_info if license_info is not None else resolve_active_license()
    out_dir.mkdir(parents=True, exist_ok=True)

    bg_lines_m: list[list[tuple[float, float]]] = []
    all_bounds_m: list[tuple[float, float, float, float]] = []
    bg_stride = max(1, len(all_items) // 16_000)
    for idx_it, it in enumerate(all_items):
        if it.geom is None or it.geom.is_empty:
            continue
        b = it.geom.bounds
        all_bounds_m.append((b[0] * unit_scale_to_m, b[1] * unit_scale_to_m, b[2] * unit_scale_to_m, b[3] * unit_scale_to_m))
        if idx_it % bg_stride == 0 and len(bg_lines_m) < 22_000:
            seqs = [[(x * unit_scale_to_m, y * unit_scale_to_m) for x, y in seq] for seq in _iter_xy_lines(it.geom)]
            bg_lines_m.extend(seqs)

    if all_bounds_m:
        c_bbox = [
            min(b[0] for b in all_bounds_m),
            min(b[1] for b in all_bounds_m),
            max(b[2] for b in all_bounds_m),
            max(b[3] for b in all_bounds_m),
        ]
    else:
        c_bbox = [0.0, 0.0, 20.0, 15.0]

    legend_handles = [
        mpatches.Patch(facecolor=spec["color"], edgecolor=spec["color"], label=spec["label"])
        for spec in QA_FLAG_PALETTE.values()
    ]

    def _render_subset(sub_flags: list[dict[str, Any]], out_png: Path, title_txt: str, *, full_plan: bool) -> str:
        fig, ax = plt.subplots(figsize=(10.2, 7.0), dpi=180)
        fig.patch.set_facecolor("#FFFFFF")
        ax.set_facecolor("#FFFFFF")

        if pdf_backdrop_pages:
            for bd in pdf_backdrop_pages:
                ex = bd["extent_raw"]
                ax.imshow(
                    bd["rgb"],
                    extent=[ex[0] * unit_scale_to_m, ex[1] * unit_scale_to_m, ex[2] * unit_scale_to_m, ex[3] * unit_scale_to_m],
                    origin="upper",
                    alpha=0.26,
                    zorder=1,
                )
        if bg_lines_m:
            ax.add_collection(LineCollection(bg_lines_m, colors="#64748B", linewidths=0.45, alpha=0.18, zorder=2))

        f_bounds_m: list[list[float]] = []
        callouts: list[tuple[float, float, str, str, str]] = []

        for fl in sub_flags:
            code = str(fl.get("code") or "UNMATCHED_PLAN_CIRCUIT")
            sub_code = str(fl.get("sub_code") or "")
            spec = QA_FLAG_PALETTE.get(code, QA_FLAG_PALETTE["UNMATCHED_PLAN_CIRCUIT"])
            col = spec["color"]
            fill_c = spec["fill"]
            marker = spec["marker"]
            fid = str(fl.get("flag_id") or "")
            geoms = flag_geoms_by_id.get(fid) or []

            fl_lines: list[list[tuple[float, float]]] = []
            fl_polys: list[tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]] = []
            fl_pts: list[tuple[float, float]] = []
            for g in geoms:
                _collect_foreground_geom(g, fl_lines, fl_polys, fl_pts, unit_scale_to_m)
                if g is not None and not g.is_empty:
                    gb = g.bounds
                    gb_m = [gb[0] * unit_scale_to_m, gb[1] * unit_scale_to_m, gb[2] * unit_scale_to_m, gb[3] * unit_scale_to_m]
                    if _is_finite_bbox(gb_m):
                        f_bounds_m.append(gb_m)

            for ext_ring, hole_rings in fl_polys[:200]:
                _add_polygon_patch(ax, ext_ring, hole_rings, facecolor=col, edgecolor=col, alpha=0.35, linewidth=1.6, zorder=4)
            if fl_lines:
                lstyle = "--" if sub_code == "BROKEN_DRAWN_ROUTE" else "-"
                ax.add_collection(LineCollection(fl_lines, colors=col, linewidths=2.4, linestyles=lstyle, alpha=0.95, zorder=5))
            if fl_pts:
                ax.scatter(
                    [p[0] for p in fl_pts],
                    [p[1] for p in fl_pts],
                    c=col,
                    edgecolors="#111827",
                    linewidths=0.8,
                    s=82,
                    marker=marker,
                    zorder=6,
                )

            pos_raw = fl.get("position_raw")
            if isinstance(pos_raw, list) and len(pos_raw) == 2:
                px_m, py_m = float(pos_raw[0]) * unit_scale_to_m, float(pos_raw[1]) * unit_scale_to_m
                f_bounds_m.append([px_m, py_m, px_m, py_m])
                if not fl_pts and not fl_lines and not fl_polys:
                    ax.scatter([px_m], [py_m], c=col, edgecolors="#111827", linewidths=0.8, s=90, marker=marker, zorder=6)
                tag_core = str(fl.get("circuit_no") or fl.get("layer_or_class") or fid)
                panel_p = str(fl.get("panel_id") or "")
                ref_s = f"{panel_p}/{tag_core}" if (panel_p and tag_core and panel_p not in tag_core) else tag_core
                if code == "CIRCUIT_POINT_COUNT_MISMATCH" and fl.get("plan_count") is not None and fl.get("schedule_count") is not None:
                    lbl = f"{fid} {ref_s}: Plan {fl['plan_count']} vs DB {fl['schedule_count']}"
                elif sub_code == "HOMERUN_NOT_DRAWN":
                    lbl = f"{fid} {ref_s}: HOMERUN NOT DRAWN (0.00m)"
                elif sub_code == "CONDUIT_UP_STUB":
                    lbl = f"{fid} {ref_s}: CONDUIT UP STUB (0.00m)"
                elif sub_code == "BROKEN_DRAWN_ROUTE":
                    lbl = f"{fid} {ref_s}: BROKEN ROUTE"
                elif code == "UNASSIGNED_SYMBOL":
                    lbl = f"{fid} {tag_core}: {fl.get('plan_count') or ''} Unassigned".strip()
                elif code == "UNLINKED_CIRCUIT_TO_DB":
                    lbl = f"{fid} {ref_s}: No Parent DB"
                elif code == "AMBIGUOUS_CIRCUIT_ASSIGNMENT":
                    lbl = f"{fid} {ref_s}: Ambiguous (0.00m)"
                elif code == "SYSTEM_TYPE_MIXING":
                    lbl = f"{fid} {ref_s}: System Mixing"
                elif code == "DB_SCHEDULE_UNEXTRACTED":
                    lbl = f"{fid} DB Schedule Unextracted"
                elif code == "MISSING_PLAN_CIRCUIT":
                    lbl = f"{fid} {ref_s}: Missing on Plan"
                else:
                    lbl = f"{fid} {ref_s}: Unmatched in DB"
                callouts.append((px_m, py_m, _sanitize_mpl_text(lbl.replace("\u2014", "-").replace("|", "-"))[:56], col, fill_c))

        if full_plan or not f_bounds_m:
            cw = max(1.0, c_bbox[2] - c_bbox[0])
            ch = max(1.0, c_bbox[3] - c_bbox[1])
            xlim_lo, xlim_hi = c_bbox[0] - cw * 0.12, c_bbox[2] + cw * 0.12
            ylim_lo, ylim_hi = c_bbox[1] - ch * 0.12, c_bbox[3] + ch * 0.18
        else:
            gx0 = min(b[0] for b in f_bounds_m)
            gy0 = min(b[1] for b in f_bounds_m)
            gx1 = max(b[2] for b in f_bounds_m)
            gy1 = max(b[3] for b in f_bounds_m)
            cw = max(3.0, gx1 - gx0, (c_bbox[2] - c_bbox[0]) * 0.28)
            ch = max(3.0, gy1 - gy0, (c_bbox[3] - c_bbox[1]) * 0.28)
            cx_m, cy_m = 0.5 * (gx0 + gx1), 0.5 * (gy0 + gy1)
            xlim_lo, xlim_hi = cx_m - cw * 0.72, cx_m + cw * 0.72
            ylim_lo, ylim_hi = cy_m - ch * 0.72, cy_m + ch * 0.80
            # Aspect-safe viewport expansion so narrow portrait crops never crush horizontal callout badges
            s_x_qa = xlim_hi - xlim_lo
            s_y_qa = ylim_hi - ylim_lo
            if s_x_qa / max(s_y_qa, 1e-3) < 0.85:
                target_sx_qa = 0.85 * s_y_qa
                xlim_lo, xlim_hi = cx_m - target_sx_qa * 0.5, cx_m + target_sx_qa * 0.5

        ax.set_xlim(xlim_lo, xlim_hi)
        ax.set_ylim(ylim_lo, ylim_hi)
        ax.set_aspect("equal", adjustable="box")
        fig.canvas.draw()
        agg_renderer = fig.canvas.get_renderer()
        ax_pixel_bb = ax.get_window_extent(agg_renderer)
        span_y = max(1e-3, ylim_hi - ylim_lo)

        placed_boxes: list[tuple[float, float, float, float]] = []
        prior_anchors: list[tuple[float, float]] = []
        span_x_m = max(1e-3, xlim_hi - xlim_lo)
        for cx, cy, lbl, col, fill_c in callouts[:20]:
            same_band = any(abs(py - cy) < span_y * 0.08 and abs(px - cx) < span_x_m * 0.30 for px, py in prior_anchors)
            p_dy = -span_y * 0.055 if same_band else span_y * 0.045
            p_va = "top" if same_band else "bottom"
            prior_anchors.append((cx, cy))
            _place_non_overlapping_annotation(
                ax,
                cx,
                cy,
                lbl,
                xlim=(xlim_lo, xlim_hi),
                ylim=(ylim_lo, ylim_hi),
                placed_boxes=placed_boxes,
                pref_dy=p_dy,
                va=p_va,
                fg_color=col,
                fc_color=fill_c,
                ec_color=col,
                alpha=0.93,
                renderer=agg_renderer,
                ax_bb=ax_pixel_bb,
            )

        ax.legend(
            handles=legend_handles,
            loc="upper center",
            bbox_to_anchor=(0.5, -0.09),
            ncol=3,
            fontsize=7.2,
            frameon=True,
            facecolor="#FFFFFF",
            edgecolor="#CBD5E1",
        )
        ax.set_xlabel("X (m)", fontsize=8)
        ax.set_ylabel("Y (m)", fontsize=8)
        ax.set_title(
            _sanitize_mpl_text(title_txt.replace("\u2014", "-").replace("|", "-")),
            fontsize=9.5,
            fontweight="bold",
            parse_math=False,
        )
        ax.grid(True, linestyle=":", alpha=0.28)
        png_meta = _apply_proof_attribution(fig, active_license, group_key=f"qa:{out_png.stem}")
        fig.savefig(str(out_png), dpi=180, metadata=png_meta)
        plt.close(fig)
        return str(out_png.resolve())

    generated_paths: list[str] = []
    overview_png = out_dir / "proof_qa_electrical_overview.png"
    ov_path = _render_subset(
        flags,
        overview_png,
        f"Electrical Plan vs DB Cross-Check Overview ({len(flags)} QA Flag{'s' if len(flags) != 1 else ''})",
        full_plan=True,
    )
    generated_paths.append(ov_path)

    by_code: dict[str, list[dict[str, Any]]] = {}
    for fl in flags:
        by_code.setdefault(str(fl.get("code") or ""), []).append(fl)

    by_code_png: dict[str, str] = {}
    for code, code_flags in by_code.items():
        spec = QA_FLAG_PALETTE.get(code)
        if not spec:
            continue
        cls_png = out_dir / f"proof_qa_{spec['slug']}.png"
        cls_path = _render_subset(
            code_flags,
            cls_png,
            f"Electrical QA - {spec['label']} ({len(code_flags)} Flag{'s' if len(code_flags) != 1 else ''})",
            full_plan=(code in ("MISSING_PLAN_CIRCUIT", "DB_SCHEDULE_UNEXTRACTED")),
        )
        generated_paths.append(cls_path)
        by_code_png[code] = cls_path
        for fl in code_flags:
            fl["proof_image"] = cls_path

    # Link per-check proof images in the 6-check Pre-Delivery Validation scorecard
    pdv = qa_report.get("pre_delivery_validation")
    if isinstance(pdv, dict):
        for chk in pdv.get("checks") or []:
            if not isinstance(chk, dict) or int(chk.get("defect_count", 0) or 0) <= 0:
                continue
            matched_png = next((by_code_png[fc] for fc in (chk.get("flag_codes") or []) if fc in by_code_png), "")
            chk["proof_image"] = matched_png or ov_path

    qa_report["overview_proof_image"] = ov_path
    qa_report["proof_images"] = generated_paths
    return generated_paths


SYMBOL_GALLERY_TILES_PER_PAGE = 16


def render_flattened_electrical_proofs(
    *,
    all_items: Sequence[ExtractedGeomItem],
    discovery: Any,
    unit_scale_to_m: float,
    out_dir: Path,
    license_info: LicenseInfo | None = None,
    pdf_backdrop_pages: list[dict[str, Any]] | None = None,
) -> dict[str, str]:
    """Renders Phase 2B full-coverage paginated numbered visual symbol gallery and traced circuit graph overlays.

    Returns dict with keys 'symbol_gallery' (page 1), optional 'symbol_gallery_p2'.. (remaining pages so 0 clusters
    are ever hidden), and 'traced_circuits_overview' mapped to absolute PNG paths.
    """
    if discovery is None or not getattr(discovery, "active", False):
        return {}
    active_license = license_info if license_info is not None else resolve_active_license()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_paths: dict[str, str] = {}

    inst_by_id: dict[str, Any] = {s.instance_id: s for s in getattr(discovery, "symbol_instances", [])}
    edge_by_id: dict[str, Any] = {e.edge_id: e for e in getattr(discovery, "wire_edges", [])}

    # 1. Full-Coverage Paginated Numbered Visual Symbol Proof Gallery (16 tiles/page, 0 hidden clusters!)
    all_clusters = list(getattr(discovery, "symbol_clusters", []))
    if all_clusters:
        # Spatial grid over all_items so rendering 50+ gallery tiles runs in ~1s instead of scanning 85k items per tile
        g_cell = 20.0
        item_grid: dict[tuple[int, int], list[tuple[ExtractedGeomItem, tuple[float, float, float, float]]]] = {}
        for it in all_items:
            if it.geom is None or it.geom.is_empty:
                continue
            b = it.geom.bounds
            gx0_i, gx1_i = int(b[0] // g_cell), int(b[2] // g_cell)
            gy0_i, gy1_i = int(b[1] // g_cell), int(b[3] // g_cell)
            if (gx1_i - gx0_i) * (gy1_i - gy0_i) > 120:
                continue
            rec = (it, b)
            for gx in range(gx0_i, gx1_i + 1):
                for gy in range(gy0_i, gy1_i + 1):
                    item_grid.setdefault((gx, gy), []).append(rec)

        total_c = len(all_clusters)
        per_page = SYMBOL_GALLERY_TILES_PER_PAGE
        total_pages = max(1, math.ceil(total_c / per_page))
        mode_lbl = "Legend-Anchored" if discovery.discovery_mode == "LEGEND_ANCHORED" else "Visual Proof Gallery"

        for page_idx in range(total_pages):
            page_no = page_idx + 1
            page_clusters = all_clusters[page_idx * per_page : (page_idx + 1) * per_page]
            n_c = len(page_clusters)
            ncols = min(4, max(1, n_c))
            nrows = math.ceil(n_c / ncols)
            fig, axes = plt.subplots(nrows, ncols, figsize=(3.4 * ncols, 3.05 * nrows), dpi=165)
            fig.patch.set_facecolor("#FFFFFF")
            if nrows == 1 and ncols == 1:
                ax_list = [axes]
            else:
                ax_list = list(axes.flat)

            for ax in ax_list:
                ax.set_facecolor("#F8FAFC")
                ax.set_xticks([])
                ax.set_yticks([])

            for idx, cl in enumerate(page_clusters):
                ax = ax_list[idx]
                cl_insts = [inst_by_id[iid] for iid in cl.instance_ids if iid in inst_by_id]
                rep_inst = None
                if cl_insts:
                    cl_ranked = sorted(
                        cl_insts,
                        key=lambda s: (
                            len(s.item_handles),
                            (s.bbox_mm[2] - s.bbox_mm[0]) * (s.bbox_mm[3] - s.bbox_mm[1]),
                        ),
                    )
                    rep_inst = cl_ranked[(len(cl_ranked) * 3) // 4]
                if rep_inst is not None:
                    bx0, by0, bx1, by1 = rep_inst.bbox_mm
                    span = max(4.5, bx1 - bx0, by1 - by0)
                    cx, cy = 0.5 * (bx0 + bx1), 0.5 * (by0 + by1)
                    pad = span * 0.85
                    wx0, wy0, wx1, wy1 = cx - pad, cy - pad, cx + pad, cy + pad
                    sym_hset = set(rep_inst.item_handles)

                    bg_s: list[list[tuple[float, float]]] = []
                    fg_s: list[list[tuple[float, float]]] = []
                    fg_p: list[Any] = []
                    seen_ids: set[int] = set()
                    for gx in range(int(wx0 // g_cell), int(wx1 // g_cell) + 1):
                        for gy in range(int(wy0 // g_cell), int(wy1 // g_cell) + 1):
                            for it, b in item_grid.get((gx, gy), ()):
                                oid = id(it)
                                if oid in seen_ids:
                                    continue
                                seen_ids.add(oid)
                                if b[2] < wx0 or b[0] > wx1 or b[3] < wy0 or b[1] > wy1:
                                    continue
                                if it.handle in sym_hset:
                                    if it.geom.geom_type in ("Polygon", "MultiPolygon"):
                                        fg_p.append(it.geom)
                                    else:
                                        fg_s.extend(_iter_xy_lines(it.geom))
                                else:
                                    bg_s.extend(_iter_xy_lines(it.geom))
                    if bg_s:
                        ax.add_collection(LineCollection(bg_s, colors="#94A3B8", linewidths=0.5, alpha=0.35, zorder=1))
                    for poly_sym in fg_p:
                        _add_shapely_poly_patch(ax, poly_sym, facecolor="#DC2626", edgecolor="#991B1B", alpha=0.65, linewidth=1.2, zorder=3)
                    if fg_s:
                        ax.add_collection(LineCollection(fg_s, colors="#DC2626", linewidths=1.8, alpha=0.95, zorder=4))
                    ax.set_xlim(wx0, wx1)
                    ax.set_ylim(wy0, wy1)
                    ax.set_aspect("equal", adjustable="box")
                title_c = _sanitize_mpl_text(f"#{cl.cluster_no} {cl.type_code or cl.cluster_id} ({cl.count} nos)")
                sub_lbl = _sanitize_mpl_text(cl.label.replace("\u2014", "-").replace("|", "-"))[:34]
                ax.set_title(f"{title_c}\n{sub_lbl}", fontsize=7.6, fontweight="bold", color="#0F172A", pad=4, parse_math=False)

            for idx in range(n_c, len(ax_list)):
                ax_list[idx].axis("off")

            first_no = page_clusters[0].cluster_no
            last_no = page_clusters[-1].cluster_no
            if total_pages == 1:
                sup_txt = f"Discovered Electrical Symbol Clusters - {mode_lbl} ({total_c} clusters)"
                fig.suptitle(sup_txt, fontsize=9.8, fontweight="bold", color="#0F172A", y=0.98)
                fig.tight_layout(rect=(0.0, 0.025, 1.0, 0.94))
            else:
                sup_txt = (
                    f"Discovered Electrical Symbol Clusters - {mode_lbl} "
                    f"(Page {page_no}/{total_pages}: #{first_no}-#{last_no} of {total_c})"
                )
                fig.suptitle(sup_txt, fontsize=9.8, fontweight="bold", color="#0F172A", y=0.985)
                fig.text(
                    0.015,
                    0.012,
                    f"Complete gallery ({total_pages} pages): proof_symbol_gallery.png .. proof_symbol_gallery_p{total_pages}.png (0 hidden clusters)",
                    ha="left",
                    fontsize=7.3,
                    color="#475569",
                )
                fig.tight_layout(rect=(0.0, 0.035, 1.0, 0.945))
            gal_fname = "proof_symbol_gallery.png" if page_no == 1 else f"proof_symbol_gallery_p{page_no}.png"
            gal_png = out_dir / gal_fname
            png_meta = _apply_proof_attribution(fig, active_license, group_key=f"phase2b:symbol_gallery:p{page_no}")
            fig.savefig(str(gal_png), dpi=165, metadata=png_meta)
            plt.close(fig)
            out_key = "symbol_gallery" if page_no == 1 else f"symbol_gallery_p{page_no}"
            out_paths[out_key] = str(gal_png.resolve())

    # 2. Color-Coded Traced Circuit Graph Overview (Normal solid, Emergency dashed, zone dividers, arrows & ambiguous junctions)
    traced = list(getattr(discovery, "traced_circuits", []))
    if traced or getattr(discovery, "homerun_arrowheads", []):
        fig, ax = plt.subplots(figsize=(10.6, 7.6), dpi=180)
        fig.patch.set_facecolor("#FFFFFF")
        ax.set_facecolor("#FFFFFF")

        if pdf_backdrop_pages:
            for bd in pdf_backdrop_pages:
                ex = bd["extent_raw"]
                ax.imshow(
                    bd["rgb"],
                    extent=[ex[0] * unit_scale_to_m, ex[1] * unit_scale_to_m, ex[2] * unit_scale_to_m, ex[3] * unit_scale_to_m],
                    origin="upper",
                    alpha=0.22,
                    zorder=1,
                )

        bg_lines_m: list[list[tuple[float, float]]] = []
        bounds_m: list[tuple[float, float, float, float]] = []
        tr_stride = max(1, len(all_items) // 18_000)
        for idx_it, it in enumerate(all_items):
            if it.geom is None or it.geom.is_empty:
                continue
            b = it.geom.bounds
            bounds_m.append((b[0] * unit_scale_to_m, b[1] * unit_scale_to_m, b[2] * unit_scale_to_m, b[3] * unit_scale_to_m))
            if idx_it % tr_stride == 0 and len(bg_lines_m) < 24_000:
                bg_lines_m.extend(
                    [[(x * unit_scale_to_m, y * unit_scale_to_m) for x, y in seq] for seq in _iter_xy_lines(it.geom)]
                )
        if bg_lines_m:
            ax.add_collection(LineCollection(bg_lines_m, colors="#94A3B8", linewidths=0.35, alpha=0.18, zorder=2))

        # Thick DB zone dividers
        div_lines_m = [
            [(x * unit_scale_to_m, y * unit_scale_to_m) for x, y in dl.coords]
            for dl in getattr(discovery, "zone_divider_lines", [])
        ]
        if div_lines_m:
            ax.add_collection(LineCollection(div_lines_m, colors="#7C3AED", linewidths=1.8, linestyles="-.", alpha=0.75, zorder=3))

        # Traced circuits by category: Normal SOLID (blue/teal), Emergency DASHED (crimson), Ambiguous (amber)
        norm_segs: list[list[tuple[float, float]]] = []
        emerg_segs: list[list[tuple[float, float]]] = []
        amb_segs: list[list[tuple[float, float]]] = []
        hr_pts: list[tuple[float, float]] = []
        amb_pts: list[tuple[float, float]] = []

        for ckt in traced:
            target_list = amb_segs if ckt.is_ambiguous else (emerg_segs if (ckt.wire_style == "DASHED" or ckt.electrical_system_hint == "Emergency") else norm_segs)
            for eid in ckt.edge_ids:
                e = edge_by_id.get(eid)
                if e is not None:
                    target_list.append([(x * unit_scale_to_m, y * unit_scale_to_m) for x, y in e.points_mm])
            if ckt.has_homerun_arrow and ckt.homerun_pos_mm:
                hr_pts.append((ckt.homerun_pos_mm[0] * unit_scale_to_m, ckt.homerun_pos_mm[1] * unit_scale_to_m))
            if ckt.is_ambiguous and ckt.junction_pos_mm:
                amb_pts.append((ckt.junction_pos_mm[0] * unit_scale_to_m, ckt.junction_pos_mm[1] * unit_scale_to_m))

        if norm_segs:
            ax.add_collection(LineCollection(norm_segs, colors="#0284C7", linewidths=1.5, linestyles="-", alpha=0.90, zorder=4))
        if emerg_segs:
            ax.add_collection(LineCollection(emerg_segs, colors="#DC2626", linewidths=1.7, linestyles="--", alpha=0.92, zorder=5))
        if amb_segs:
            ax.add_collection(LineCollection(amb_segs, colors="#B45309", linewidths=2.2, linestyles="-", alpha=0.95, zorder=6))
        if hr_pts:
            ax.scatter([p[0] for p in hr_pts], [p[1] for p in hr_pts], c="#EA580C", edgecolors="#111827", linewidths=0.6, s=36, marker=">", zorder=7)
        if amb_pts:
            ax.scatter([p[0] for p in amb_pts], [p[1] for p in amb_pts], c="#F59E0B", edgecolors="#78350F", linewidths=1.1, s=95, marker="H", zorder=8)

        if bounds_m:
            x0 = min(b[0] for b in bounds_m)
            y0 = min(b[1] for b in bounds_m)
            x1 = max(b[2] for b in bounds_m)
            y1 = max(b[3] for b in bounds_m)
            span_x = max(1.0, x1 - x0)
            span_y = max(1.0, y1 - y0)
            pad_x, pad_y = max(1.0, span_x * 0.06), max(1.0, span_y * 0.08)
            ax.set_xlim(x0 - pad_x, x1 + pad_x)
            ax.set_ylim(y0 - pad_y, y1 + pad_y)
        else:
            span_x, span_y = 20.0, 20.0

        # Zone labels with lightweight collision nudging (show primary multi-DB zones cleanly)
        placed_z: list[tuple[float, float]] = []
        for z in getattr(discovery, "proposed_db_zones", []):
            if not (z.proposed_normal_db or z.proposed_emergency_db or z.anchor_count >= 2):
                continue
            zx, zy = z.centroid_mm[0] * unit_scale_to_m, z.centroid_mm[1] * unit_scale_to_m
            for px_z, py_z in placed_z:
                if abs(zx - px_z) < span_x * 0.45 and abs(zy - py_z) < span_y * 0.10:
                    zy += span_y * 0.08
                    if zx < px_z:
                        zx -= span_x * 0.06
                    else:
                        zx += span_x * 0.06
            placed_z.append((zx, zy))
            ax.text(
                zx,
                zy,
                _sanitize_mpl_text(f"{z.zone_id}: {z.label}")[:36],
                fontsize=7.2,
                fontweight="bold",
                color="#4C1D95",
                ha="center",
                bbox={"facecolor": "#F5F3FF", "edgecolor": "#7C3AED", "alpha": 0.90, "pad": 2.0},
                zorder=9,
                parse_math=False,
            )

        ax.set_aspect("equal", adjustable="box")
        handles_leg = [
            mpatches.Patch(color="#0284C7", label="Traced Normal Circuit (Solid Drawn Run)"),
            mpatches.Patch(color="#DC2626", label="Traced Emergency Circuit (Stitched Dashed)"),
            mpatches.Patch(color="#EA580C", label="Terminal Homerun Arrow (0.00 m Added)"),
            mpatches.Patch(color="#B45309", label="Ambiguous Junction / Shared Trunk (Quarantined)"),
            mpatches.Patch(color="#7C3AED", label="Multi-DB Zone Divider"),
        ]
        ax.legend(handles=handles_leg, loc="upper center", bbox_to_anchor=(0.5, -0.09), ncol=3, fontsize=7.0, frameon=True, facecolor="#FFFFFF", edgecolor="#CBD5E1")
        ax.set_xlabel("X (m)", fontsize=8)
        ax.set_ylabel("Y (m)", fontsize=8)
        ax.set_title(
            f"Traced Drawn Electrical Circuits ({len(traced)} subgraphs, {len(hr_pts)} Homerun Flags, {len(amb_pts)} Ambiguous)",
            fontsize=9.5,
            fontweight="bold",
            pad=10,
        )
        ax.grid(True, linestyle=":", alpha=0.25)
        fig.subplots_adjust(top=0.92, bottom=0.16, left=0.08, right=0.97)
        tr_png = out_dir / "proof_traced_circuits_overview.png"
        png_meta = _apply_proof_attribution(fig, active_license, group_key="phase2b:traced_circuits")
        fig.savefig(str(tr_png), dpi=180, metadata=png_meta)
        plt.close(fig)
        out_paths["traced_circuits_overview"] = str(tr_png.resolve())

    return out_paths
