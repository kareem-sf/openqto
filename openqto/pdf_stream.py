"""High-speed pure-Python ISO 32000-1 PDF vector, OCG, style, clipping, and XObject interpreter.

Built directly on pypdf (BSD-3-Clause) without using pypdf's token-capped ContentStream AST so 28 MB / 1.5M-op
AutoCAD PDFs parse cleanly in seconds with real W/W* clipping, recursive Form XObjects, OCG layer tracking,
style-signature clustering for flattened PDFs, exact Bezier flattening, and UserUnit/CropBox/Rotate normalization.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import struct
import tempfile
import uuid
import zlib
from array import array
from collections import OrderedDict, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject

from ._geom_compat import HAS_SHAPELY, LineString, MultiPolygon, Polygon, box
from ._rust_core import HAS_RUST_CORE, rust_tokenize_pdf_chunk_with_parens
from .geometry_ops import ExtractedGeomItem, assemble_compound_polygon

PT_TO_MM = 25.4 / 72.0

# Compiled bytes tokenizer ordered by CAD frequency (numbers and operators first; all lead classes are disjoint)
_PDF_TOKEN_RE = re.compile(
    rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
    rb"|[A-Za-z*'\"]+"
    rb"|/[^\s\[\]<>(){}/%]+"
    rb"|\[|\]"
    rb"|<<|>>"
    rb"|<[0-9A-Fa-f\s]*>"
    rb"|\((?:\\.|[^\\()])*\)"
    rb"|%[^\r\n]*"
)
# Balanced-paren tokenizer variant used whenever '(' is present in a stream chunk (ISO 32000-1 Sec. 7.3.4.2)
_PDF_TOKEN_PAREN_RE = re.compile(
    rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
    rb"|[A-Za-z*'\"]+"
    rb"|/[^\s\[\]<>(){}/%]+"
    rb"|\[|\]"
    rb"|<<|>>"
    rb"|<[0-9A-Fa-f\s]*>"
    rb"|\("
    rb"|%[^\r\n]*"
)

_TOKEN_CHUNK_BYTES = 32_768
_PDF_STREAM_CACHE_SCHEMA = "pdf_stream_v2"
_PDF_STREAM_PARSER_REV = "rev3"
_PDF_CACHE_MAGIC = b"OQPV2\x00"
_MAX_CACHE_DECOMPRESSED_BYTES = 128 * 1024 * 1024
_MAX_FORM_XOBJECT_INVOCATIONS = 2000
_MAX_FORM_XOBJECT_DECODED_BYTES = 64 * 1024 * 1024
_PDF_VECTOR_CACHE_MAX_ENTRIES = 4
_PDF_VECTOR_CACHE_MAX_SINGLE_PAGE_ITEMS = 2_000
_PDF_VECTOR_CACHE_MAX_TOTAL_ITEMS = 8_000
_PDF_VECTOR_CACHE: OrderedDict[tuple[Any, ...], PDFPageVectorData] = OrderedDict()
_PDF_VECTOR_CACHE_TOTAL_ITEMS = 0

_GEOM_KIND_TO_ID = {"curve_or_line": 0, "open_poly": 1, "closed_poly": 2, "hatch": 3}
_ID_TO_GEOM_KIND = {v: k for k, v in _GEOM_KIND_TO_ID.items()}
_DXFTYPE_TO_ID = {"PDF_LINE": 0, "PDF_PATH": 1, "PDF_POLY": 2, "PDF_FILL": 3}
_ID_TO_DXFTYPE = {v: k for k, v in _DXFTYPE_TO_ID.items()}


def _is_low_contrast_bg_rgb(rgb: tuple[float, float, float]) -> bool:
    """Returns True for unsaturated light-gray architectural xref strokes/fills (lum >= 0.45, sat < 0.18).

    Retains both dark monochrome electrical foreground (BLACK/DARKGRAY, lum < 0.45) and chromatic RGB
    electrical strokes (sat >= 0.18) as high-priority foreground.
    """
    r, g, b = rgb
    mx = max(r, g, b)
    mn = min(r, g, b)
    sat = (mx - mn) / mx if mx > 1e-4 else 0.0
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    return lum >= 0.45 and sat < 0.18


def _is_chromatic_rgb(rgb: tuple[float, float, float]) -> bool:
    """Returns True for non-neutral chromatic strokes/fills (sat >= 0.18 and value >= 0.22)."""
    r, g, b = rgb
    mx = max(r, g, b)
    if mx < 0.22:
        return False
    mn = min(r, g, b)
    return ((mx - mn) / mx) >= 0.18


@dataclass(slots=True)
class ColumnarVectorBatch:
    """Compact typed/columnar stroke & polygon table (zero-dict FFI seam for future native kernels and fast cache)."""

    layer_table: list[str]
    handles: list[str]
    layer_ids: array  # 'I'
    dxftype_ids: array  # 'B'
    geom_kind_ids: array  # 'B'
    geom_types: array  # 'B': 0=None, 1=LineString, 2=Polygon, 3=MultiPolygon
    is_closed: array  # 'B'
    raw_lengths: array  # 'd'
    raw_areas: array  # 'd'
    open_gaps: array  # 'd'
    poly_counts: array  # 'I' per item (0 for LineString, 1 for Polygon, k for MultiPolygon)
    ring_counts: array  # 'I' per polygon (1 + len(interiors))
    coord_counts: array  # 'I' per LineString or ring
    coords_xy: array  # 'd' interleaved [x0, y0, x1, y1, ...]

    @classmethod
    def from_items(cls, items: list[ExtractedGeomItem]) -> ColumnarVectorBatch:
        layer_index: dict[str, int] = {}
        layer_table: list[str] = []
        handles: list[str] = []
        layer_ids = array("I")
        dxftype_ids = array("B")
        geom_kind_ids = array("B")
        geom_types = array("B")
        is_closed = array("B")
        raw_lengths = array("d")
        raw_areas = array("d")
        open_gaps = array("d")
        poly_counts = array("I")
        ring_counts = array("I")
        coord_counts = array("I")
        coords_xy = array("d")

        def _append_ring(coords_seq: Any) -> None:
            pts = list(coords_seq)
            coord_counts.append(len(pts))
            for x, y in pts:
                coords_xy.append(float(x))
                coords_xy.append(float(y))

        for it in items:
            lid = layer_index.get(it.layer)
            if lid is None:
                lid = len(layer_table)
                layer_index[it.layer] = lid
                layer_table.append(it.layer)
            handles.append(it.handle)
            layer_ids.append(lid)
            dxftype_ids.append(_DXFTYPE_TO_ID.get(it.dxftype, 1))
            geom_kind_ids.append(_GEOM_KIND_TO_ID.get(it.geom_kind, 0))
            is_closed.append(1 if it.is_closed else 0)
            raw_lengths.append(float(it.raw_length))
            raw_areas.append(float(it.raw_area))
            open_gaps.append(float(it.open_gap_raw))
            g = it.geom
            if g is None:
                geom_types.append(0)
                poly_counts.append(0)
            elif g.geom_type == "LineString":
                geom_types.append(1)
                poly_counts.append(0)
                _append_ring(g.coords)
            elif g.geom_type == "Polygon":
                geom_types.append(2)
                poly_counts.append(1)
                ring_counts.append(1 + len(g.interiors))
                _append_ring(g.exterior.coords)
                for hole in g.interiors:
                    _append_ring(hole.coords)
            elif g.geom_type == "MultiPolygon":
                parts = list(g.geoms)
                geom_types.append(3)
                poly_counts.append(len(parts))
                for p in parts:
                    ring_counts.append(1 + len(p.interiors))
                    _append_ring(p.exterior.coords)
                    for hole in p.interiors:
                        _append_ring(hole.coords)
            else:
                geom_types.append(0)
                poly_counts.append(0)

        return cls(
            layer_table=layer_table,
            handles=handles,
            layer_ids=layer_ids,
            dxftype_ids=dxftype_ids,
            geom_kind_ids=geom_kind_ids,
            geom_types=geom_types,
            is_closed=is_closed,
            raw_lengths=raw_lengths,
            raw_areas=raw_areas,
            open_gaps=open_gaps,
            poly_counts=poly_counts,
            ring_counts=ring_counts,
            coord_counts=coord_counts,
            coords_xy=coords_xy,
        )

    def to_items(self) -> list[ExtractedGeomItem]:
        n = len(self.handles)
        items: list[ExtractedGeomItem] = []
        r_cursor = 0
        c_cursor = 0
        xy_cursor = 0
        xy = self.coords_xy

        def _read_ring() -> list[tuple[float, float]]:
            nonlocal c_cursor, xy_cursor
            cnt = self.coord_counts[c_cursor]
            c_cursor += 1
            pts = [(xy[xy_cursor + 2 * k], xy[xy_cursor + 2 * k + 1]) for k in range(cnt)]
            xy_cursor += 2 * cnt
            return pts

        for i in range(n):
            gt = self.geom_types[i]
            geom: Any = None
            if gt == 1:
                geom = LineString(_read_ring())
            elif gt == 2:
                rc = self.ring_counts[r_cursor]
                r_cursor += 1
                ext = _read_ring()
                holes = [_read_ring() for _ in range(rc - 1)]
                geom = Polygon(ext, holes)
            elif gt == 3:
                pc = self.poly_counts[i]
                parts: list[Polygon] = []
                for _ in range(pc):
                    rc = self.ring_counts[r_cursor]
                    r_cursor += 1
                    ext = _read_ring()
                    holes = [_read_ring() for _ in range(rc - 1)]
                    parts.append(Polygon(ext, holes))
                geom = MultiPolygon(parts) if parts else Polygon()
            h = self.handles[i]
            items.append(
                ExtractedGeomItem(
                    handle=h,
                    root_handle=h,
                    layer=self.layer_table[self.layer_ids[i]],
                    dxftype=_ID_TO_DXFTYPE.get(self.dxftype_ids[i], "PDF_PATH"),
                    geom_kind=_ID_TO_GEOM_KIND.get(self.geom_kind_ids[i], "curve_or_line"),
                    geom=geom,
                    raw_length=self.raw_lengths[i],
                    raw_area=self.raw_areas[i],
                    is_closed=bool(self.is_closed[i]),
                    open_gap_raw=self.open_gaps[i],
                )
            )
        return items

    def to_bytes(self) -> bytes:
        hdr = json.dumps(
            {
                "layers": self.layer_table,
                "handles_blob": "\n".join(self.handles),
                "n": len(self.handles),
                "n_rings": len(self.ring_counts),
                "n_cc": len(self.coord_counts),
                "n_xy": len(self.coords_xy),
            },
            separators=(",", ":"),
        ).encode("utf-8")
        parts = [
            struct.pack("<I", len(hdr)),
            hdr,
            self.layer_ids.tobytes(),
            self.dxftype_ids.tobytes(),
            self.geom_kind_ids.tobytes(),
            self.geom_types.tobytes(),
            self.is_closed.tobytes(),
            self.raw_lengths.tobytes(),
            self.raw_areas.tobytes(),
            self.open_gaps.tobytes(),
            self.poly_counts.tobytes(),
            self.ring_counts.tobytes(),
            self.coord_counts.tobytes(),
            self.coords_xy.tobytes(),
        ]
        return b"".join(parts)

    @classmethod
    def from_bytes(cls, blob: bytes) -> ColumnarVectorBatch:
        pos = 0
        (hdr_len,) = struct.unpack_from("<I", blob, pos)
        pos += 4
        meta = json.loads(blob[pos : pos + hdr_len].decode("utf-8"))
        pos += hdr_len
        n = int(meta["n"])
        n_rings = int(meta["n_rings"])
        n_cc = int(meta["n_cc"])
        n_xy = int(meta["n_xy"])

        def _take(tc: str, count: int) -> array:
            nonlocal pos
            arr = array(tc)
            nbytes = count * arr.itemsize
            arr.frombytes(blob[pos : pos + nbytes])
            pos += nbytes
            return arr

        handles = meta["handles_blob"].split("\n") if n > 0 else []
        return cls(
            layer_table=[str(x) for x in meta["layers"]],
            handles=handles,
            layer_ids=_take("I", n),
            dxftype_ids=_take("B", n),
            geom_kind_ids=_take("B", n),
            geom_types=_take("B", n),
            is_closed=_take("B", n),
            raw_lengths=_take("d", n),
            raw_areas=_take("d", n),
            open_gaps=_take("d", n),
            poly_counts=_take("I", n),
            ring_counts=_take("I", n_rings),
            coord_counts=_take("I", n_cc),
            coords_xy=_take("d", n_xy),
        )


def clear_pdf_stream_cache() -> None:
    """Clears the bounded in-process PDF page vector cache (used for cold-start benchmarks and isolation)."""
    global _PDF_VECTOR_CACHE_TOTAL_ITEMS
    _PDF_VECTOR_CACHE.clear()
    _PDF_VECTOR_CACHE_TOTAL_ITEMS = 0


def _skip_pdf_literal_string(data: bytes, start: int) -> int:
    """Advances past an ISO 32000-1 PDF literal string `(...)` starting at `(`, handling escapes and balanced nesting."""
    n = len(data)
    pos = start + 1
    depth = 1
    while pos < n and depth > 0:
        b = data[pos]
        if b == 92:  # '\\'
            pos += 2
            continue
        if b == 40:  # '('
            depth += 1
        elif b == 41:  # ')'
            depth -= 1
        pos += 1
    return pos


def _tokenize_pdf_chunk_with_parens(raw_bytes: bytes, start: int, end_target: int) -> tuple[list[bytes], int]:
    """Tokenizes raw_bytes from start up to at least end_target, preserving balanced nested `(...)` literal strings."""
    toks: list[bytes] = []
    search = _PDF_TOKEN_PAREN_RE.search
    pos = start
    n = len(raw_bytes)
    while pos < n:
        m = search(raw_bytes, pos)
        if m is None:
            pos = n
            break
        tok = m.group(0)
        if tok == b"(":
            new_pos = _skip_pdf_literal_string(raw_bytes, m.start())
            toks.append(raw_bytes[m.start() : new_pos])
            pos = new_pos
        else:
            toks.append(tok)
            pos = m.end()
        if pos >= end_target:
            break
    return toks, pos


def _iter_token_chunks(raw_bytes: bytes) -> Iterator[list[bytes]]:
    """Yields token lists in bounded ~32 KB chunks without splitting literal/hex strings or comments."""
    n = len(raw_bytes)
    if HAS_RUST_CORE and rust_tokenize_pdf_chunk_with_parens is not None:
        pos = 0
        while pos < n:
            end = min(n, pos + _TOKEN_CHUNK_BYTES)
            chunk_toks, last_end = rust_tokenize_pdf_chunk_with_parens(raw_bytes, pos, end)
            if chunk_toks:
                yield chunk_toks
            if last_end <= pos:
                break
            pos = last_end
        return
    has_paren = b"(" in raw_bytes
    if n <= _TOKEN_CHUNK_BYTES:
        if has_paren:
            toks, _ = _tokenize_pdf_chunk_with_parens(raw_bytes, 0, n)
            yield toks
        else:
            yield _PDF_TOKEN_RE.findall(raw_bytes)
        return
    has_str_delim = has_paren or (b"<" in raw_bytes)
    pos = 0
    findall = _PDF_TOKEN_RE.findall
    while pos < n:
        end = min(n, pos + _TOKEN_CHUNK_BYTES)
        if end < n:
            nl = raw_bytes.find(b"\n", end)
            split_end = (nl + 1) if (nl != -1 and nl - end <= 4096) else -1
            if split_end != -1 and (
                not has_str_delim
                or (raw_bytes.find(b"(", pos, split_end) == -1 and raw_bytes.find(b"<", pos, split_end) == -1)
            ):
                yield findall(raw_bytes, pos, split_end)
                pos = split_end
                continue
            chunk_toks, last_end = _tokenize_pdf_chunk_with_parens(raw_bytes, pos, end)
            if chunk_toks:
                yield chunk_toks
            if last_end <= pos:
                break
            pos = last_end
        else:
            if has_paren and raw_bytes.find(b"(", pos, n) != -1:
                chunk_toks, _ = _tokenize_pdf_chunk_with_parens(raw_bytes, pos, n)
                if chunk_toks:
                    yield chunk_toks
            else:
                yield findall(raw_bytes, pos, n)
            break


def _fast_small_polygon_area_le_002(raw_pts: list[tuple[float, float]], bw: float, bh: float) -> bool:
    """Lossless prefilter proving Polygon(ring).buffer(0).intersection(clip).area <= 0.02 without calling GEOS."""
    if bw * bh <= 0.019999:
        return True
    n = len(raw_pts)
    if n >= 2 and abs(raw_pts[-1][0] - raw_pts[0][0]) <= 1e-9 and abs(raw_pts[-1][1] - raw_pts[0][1]) <= 1e-9:
        n -= 1
    if n < 3:
        return True
    if n == 3:
        x0, y0 = raw_pts[0]
        x1, y1 = raw_pts[1]
        x2, y2 = raw_pts[2]
        return 0.5 * abs((x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)) <= 0.019999
    if n == 4:
        p0, p1, p2, p3 = raw_pts[0], raw_pts[1], raw_pts[2], raw_pts[3]
        c0 = (p1[0] - p0[0]) * (p2[1] - p1[1]) - (p1[1] - p0[1]) * (p2[0] - p1[0])
        c1 = (p2[0] - p1[0]) * (p3[1] - p2[1]) - (p2[1] - p1[1]) * (p3[0] - p2[0])
        c2 = (p3[0] - p2[0]) * (p0[1] - p3[1]) - (p3[1] - p2[1]) * (p0[0] - p3[0])
        c3 = (p0[0] - p3[0]) * (p1[1] - p0[1]) - (p0[1] - p3[1]) * (p1[0] - p0[0])
        if (c0 >= -1e-12 and c1 >= -1e-12 and c2 >= -1e-12 and c3 >= -1e-12) or (
            c0 <= 1e-12 and c1 <= 1e-12 and c2 <= 1e-12 and c3 <= 1e-12
        ):
            area2 = abs(
                (p0[0] * p1[1] - p1[0] * p0[1])
                + (p1[0] * p2[1] - p2[0] * p1[1])
                + (p2[0] * p3[1] - p3[0] * p2[1])
                + (p3[0] * p0[1] - p0[0] * p3[1])
            )
            return 0.5 * area2 <= 0.019999
    return False


def _serialize_geom_json(geom: Any) -> dict[str, Any] | None:
    if geom is None:
        return None
    gt = geom.geom_type
    if gt == "LineString":
        return {"t": "L", "c": [[round(float(x), 6), round(float(y), 6)] for x, y in geom.coords]}
    if gt == "Polygon":
        return {
            "t": "P",
            "e": [[round(float(x), 6), round(float(y), 6)] for x, y in geom.exterior.coords],
            "h": [[[round(float(x), 6), round(float(y), 6)] for x, y in r.coords] for r in geom.interiors],
        }
    if gt == "MultiPolygon":
        return {
            "t": "MP",
            "p": [
                {
                    "e": [[round(float(x), 6), round(float(y), 6)] for x, y in p.exterior.coords],
                    "h": [[[round(float(x), 6), round(float(y), 6)] for x, y in r.coords] for r in p.interiors],
                }
                for p in geom.geoms
            ],
        }
    return None


def _deserialize_geom_json(payload: dict[str, Any] | None) -> Any:
    if not payload:
        return None
    t = payload.get("t")
    if t == "L":
        return LineString([(float(x), float(y)) for x, y in payload["c"]])
    if t == "P":
        ext = [(float(x), float(y)) for x, y in payload["e"]]
        holes = [[(float(x), float(y)) for x, y in r] for r in payload.get("h", [])]
        return Polygon(ext, holes)
    if t == "MP":
        parts = [
            Polygon(
                [(float(x), float(y)) for x, y in p["e"]],
                [[(float(x), float(y)) for x, y in r] for r in p.get("h", [])],
            )
            for p in payload.get("p", [])
        ]
        return MultiPolygon(parts) if parts else Polygon()
    return None


def _clone_page_vector_data(src: PDFPageVectorData) -> PDFPageVectorData:
    return PDFPageVectorData(
        page_index=src.page_index,
        paper_width_mm=src.paper_width_mm,
        paper_height_mm=src.paper_height_mm,
        user_unit=src.user_unit,
        rotate_deg=src.rotate_deg,
        media_box_pt=list(src.media_box_pt),
        crop_box_pt=list(src.crop_box_pt),
        has_ocg_layers=src.has_ocg_layers,
        ocg_names=list(src.ocg_names),
        off_ocg_names=set(src.off_ocg_names),
        items=[replace(it) for it in src.items],
        images=[replace(img) for img in src.images],
        clip_viewports=[replace(vp) for vp in src.clip_viewports],
        raw_path_op_count=src.raw_path_op_count,
        raw_text_op_count=src.raw_text_op_count,
        micro_glyph_stroke_count=src.micro_glyph_stroke_count,
        clipped_out_count=src.clipped_out_count,
        truncated_count=src.truncated_count,
        foreground_item_count=src.foreground_item_count,
        background_item_count=src.background_item_count,
        foreground_truncated_count=src.foreground_truncated_count,
        background_truncated_count=src.background_truncated_count,
        form_xobject_count=src.form_xobject_count,
        style_signatures=dict(src.style_signatures),
    )


def _ensure_private_cache_dir(cache_dir: Path) -> Path | None:
    """Returns a verified user-owned cache directory, scoping directly-passed system temp dirs to UID 0o700."""
    try:
        tmp_root = Path(tempfile.gettempdir()).resolve()
        target = cache_dir
        if target.exists() and target.is_symlink():
            return None
        resolved = target.resolve()
        if resolved == tmp_root:
            uid_tag = str(os.getuid()) if hasattr(os, "getuid") else "user"
            target = resolved / f"openqto_pdf_cache_{uid_tag}"
        if target.exists() and target.is_symlink():
            return None
        created = not target.exists()
        target.mkdir(parents=True, exist_ok=True)
        in_tmp = False
        try:
            in_tmp = target.resolve().is_relative_to(tmp_root)
        except Exception:
            in_tmp = False
        if created or in_tmp:
            try:
                os.chmod(target, 0o700)
            except OSError:
                pass
        if hasattr(os, "getuid"):
            st = target.stat()
            if st.st_uid != os.getuid():
                return None
        return target
    except Exception:
        return None


def _save_page_vector_json(cache_path: Path, data: PDFPageVectorData) -> None:
    """Writes zero-pickle page cache: compact JSON (pdf_stream_v1) for <=15k items, or zlib columnar bin (pdf_stream_v2) for dense >15k sheets."""
    try:
        safe_parent = _ensure_private_cache_dir(cache_path.parent)
        if safe_parent is None:
            return
        cache_path = safe_parent / cache_path.name
        json_path = cache_path.with_suffix(".json")
        if cache_path.is_symlink() or json_path.is_symlink():
            return
        use_compact_bin = len(data.items) > 15_000
        meta: dict[str, Any] = {
            "schema": _PDF_STREAM_CACHE_SCHEMA if use_compact_bin else "pdf_stream_v1",
            "page_index": data.page_index,
            "paper_width_mm": data.paper_width_mm,
            "paper_height_mm": data.paper_height_mm,
            "user_unit": data.user_unit,
            "rotate_deg": data.rotate_deg,
            "media_box_pt": data.media_box_pt,
            "crop_box_pt": data.crop_box_pt,
            "has_ocg_layers": data.has_ocg_layers,
            "ocg_names": data.ocg_names,
            "off_ocg_names": sorted(data.off_ocg_names),
            "raw_path_op_count": data.raw_path_op_count,
            "raw_text_op_count": data.raw_text_op_count,
            "micro_glyph_stroke_count": data.micro_glyph_stroke_count,
            "clipped_out_count": data.clipped_out_count,
            "truncated_count": data.truncated_count,
            "foreground_item_count": data.foreground_item_count,
            "background_item_count": data.background_item_count,
            "foreground_truncated_count": data.foreground_truncated_count,
            "background_truncated_count": data.background_truncated_count,
            "form_xobject_count": data.form_xobject_count,
            "style_signatures": data.style_signatures,
            "images": [
                {
                    "name": im.name,
                    "page_index": im.page_index,
                    "bbox_mm": list(im.bbox_mm),
                    "pixel_width": im.pixel_width,
                    "pixel_height": im.pixel_height,
                    "dpi_x": im.dpi_x,
                    "dpi_y": im.dpi_y,
                    "area_ratio": im.area_ratio,
                }
                for im in data.images
            ],
            "clip_viewports": [
                {
                    "bbox_mm": list(vp.bbox_mm),
                    "area_ratio": vp.area_ratio,
                    "primitive_count": vp.primitive_count,
                }
                for vp in data.clip_viewports
            ],
        }
        if not use_compact_bin:
            meta["items"] = [
                {
                    "h": it.handle,
                    "l": it.layer,
                    "dt": it.dxftype,
                    "gk": it.geom_kind,
                    "g": _serialize_geom_json(it.geom),
                    "rl": it.raw_length,
                    "ra": it.raw_area,
                    "cl": it.is_closed,
                    "og": it.open_gap_raw,
                }
                for it in data.items
            ]
            tmp_path = json_path.with_name(f"{json_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            try:
                tmp_path.write_text(json.dumps(meta, separators=(",", ":")), encoding="utf-8")
                tmp_path.replace(json_path)
                # Remove any stale sibling .bin cache so it can never shadow the newer .json cache
                cache_path.unlink(missing_ok=True)
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass
            return
        meta_bytes = json.dumps(meta, separators=(",", ":")).encode("utf-8")
        batch = ColumnarVectorBatch.from_items(data.items)
        tmp_path = cache_path.with_name(f"{cache_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            comp = zlib.compressobj(level=1)
            with tmp_path.open("wb") as fh:
                fh.write(_PDF_CACHE_MAGIC)
                fh.write(comp.compress(struct.pack("<I", len(meta_bytes))))
                fh.write(comp.compress(meta_bytes))
                fh.write(comp.compress(batch.to_bytes()))
                fh.write(comp.flush())
            tmp_path.replace(cache_path)
            # Remove any stale sibling .json cache
            json_path.unlink(missing_ok=True)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
        del batch
    except Exception:
        pass


def _decompress_bounded_zlib(payload: bytes, max_bytes: int = _MAX_CACHE_DECOMPRESSED_BYTES) -> bytes | None:
    """Decompresses a zlib stream strictly capped at max_bytes, rejecting bombs and truncated streams."""
    try:
        decomp = zlib.decompressobj()
        out = decomp.decompress(payload, max_bytes)
        if decomp.unconsumed_tail:
            return None
        rem = max_bytes - len(out)
        if rem > 0:
            tail = decomp.flush(rem)
            if tail:
                out += tail
        if not decomp.eof or len(out) > max_bytes:
            return None
        return out
    except Exception:
        return None


def _load_page_vector_json(cache_path: Path) -> PDFPageVectorData | None:
    try:
        raw: Any = None
        items: list[ExtractedGeomItem] = []
        json_path = cache_path.with_suffix(".json")
        has_bin = cache_path.is_file() and not cache_path.is_symlink()
        has_json = json_path.is_file() and not json_path.is_symlink()
        if not has_bin and not has_json:
            return None
        if hasattr(os, "getuid"):
            uid = os.getuid()
            if has_bin and cache_path.stat().st_uid != uid:
                has_bin = False
            if has_json and json_path.stat().st_uid != uid:
                has_json = False
            if not has_bin and not has_json:
                return None
        # If both sibling cache files somehow coexist, read strictly the newer one
        prefer_bin = has_bin and (not has_json or cache_path.stat().st_mtime_ns >= json_path.stat().st_mtime_ns)
        if prefer_bin:
            if cache_path.stat().st_size > _MAX_CACHE_DECOMPRESSED_BYTES:
                return None
            blob = cache_path.read_bytes()
            if not blob.startswith(_PDF_CACHE_MAGIC):
                return None
            raw_blob = _decompress_bounded_zlib(blob[len(_PDF_CACHE_MAGIC) :], _MAX_CACHE_DECOMPRESSED_BYTES)
            if raw_blob is None or len(raw_blob) < 4:
                return None
            (meta_len,) = struct.unpack_from("<I", raw_blob, 0)
            if 4 + meta_len > len(raw_blob):
                return None
            raw = json.loads(raw_blob[4 : 4 + meta_len].decode("utf-8"))
            if not isinstance(raw, dict) or raw.get("schema") != _PDF_STREAM_CACHE_SCHEMA:
                return None
            items = ColumnarVectorBatch.from_bytes(raw_blob[4 + meta_len :]).to_items()
        else:
            if json_path.stat().st_size > _MAX_CACHE_DECOMPRESSED_BYTES:
                return None
            raw = json.loads(json_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or raw.get("schema") != "pdf_stream_v1":
                return None
            for it in raw.get("items", []):
                h = str(it["h"])
                items.append(
                    ExtractedGeomItem(
                        handle=h,
                        root_handle=h,
                        layer=str(it["l"]),
                        dxftype=str(it["dt"]),
                        geom_kind=str(it["gk"]),
                        geom=_deserialize_geom_json(it.get("g")),
                        raw_length=float(it["rl"]),
                        raw_area=float(it["ra"]),
                        is_closed=bool(it["cl"]),
                        open_gap_raw=float(it["og"]),
                    )
                )
        images = [
            PDFImagePlacement(
                name=str(im["name"]),
                page_index=int(im["page_index"]),
                bbox_mm=(float(im["bbox_mm"][0]), float(im["bbox_mm"][1]), float(im["bbox_mm"][2]), float(im["bbox_mm"][3])),
                pixel_width=int(im["pixel_width"]),
                pixel_height=int(im["pixel_height"]),
                dpi_x=float(im["dpi_x"]),
                dpi_y=float(im["dpi_y"]),
                area_ratio=float(im["area_ratio"]),
            )
            for im in raw.get("images", [])
        ]
        vps = [
            PDFClipViewport(
                bbox_mm=(float(vp["bbox_mm"][0]), float(vp["bbox_mm"][1]), float(vp["bbox_mm"][2]), float(vp["bbox_mm"][3])),
                area_ratio=float(vp["area_ratio"]),
                primitive_count=int(vp["primitive_count"]),
            )
            for vp in raw.get("clip_viewports", [])
        ]
        return PDFPageVectorData(
            page_index=int(raw["page_index"]),
            paper_width_mm=float(raw["paper_width_mm"]),
            paper_height_mm=float(raw["paper_height_mm"]),
            user_unit=float(raw["user_unit"]),
            rotate_deg=int(raw["rotate_deg"]),
            media_box_pt=[float(x) for x in raw["media_box_pt"]],
            crop_box_pt=[float(x) for x in raw["crop_box_pt"]],
            has_ocg_layers=bool(raw["has_ocg_layers"]),
            ocg_names=[str(x) for x in raw["ocg_names"]],
            off_ocg_names={str(x) for x in raw.get("off_ocg_names", [])},
            items=items,
            images=images,
            clip_viewports=vps,
            raw_path_op_count=int(raw["raw_path_op_count"]),
            raw_text_op_count=int(raw["raw_text_op_count"]),
            micro_glyph_stroke_count=int(raw["micro_glyph_stroke_count"]),
            clipped_out_count=int(raw["clipped_out_count"]),
            truncated_count=int(raw["truncated_count"]),
            foreground_item_count=int(raw.get("foreground_item_count", 0)),
            background_item_count=int(raw.get("background_item_count", 0)),
            foreground_truncated_count=int(raw.get("foreground_truncated_count", 0)),
            background_truncated_count=int(raw.get("background_truncated_count", 0)),
            form_xobject_count=int(raw["form_xobject_count"]),
            style_signatures={str(k): str(v) for k, v in raw.get("style_signatures", {}).items()},
        )
    except Exception:
        return None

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
    foreground_item_count: int = 0
    background_item_count: int = 0
    foreground_truncated_count: int = 0
    background_truncated_count: int = 0
    form_xobject_count: int = 0
    style_signatures: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class _GState:
    ctm: tuple[float, float, float, float, float, float] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    line_width: float = 1.0
    dash: tuple[int, ...] = ()
    stroke_rgb: tuple[float, float, float] = (0.0, 0.0, 0.0)
    fill_rgb: tuple[float, float, float] = (0.0, 0.0, 0.0)
    fill_alpha: float = 1.0
    stroke_alpha: float = 1.0
    clip_box_mm: tuple[float, float, float, float] = (0.0, 0.0, 1e9, 1e9)
    clip_poly_mm: Any = None
    clip_poly_is_rect: bool = False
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
            clip_poly_is_rect=self.clip_poly_is_rect,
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
    delta = mx - mn
    sat = delta / mx if mx > 1e-4 else 0.0
    if mx < 0.22:
        return "BLACK"
    if mn > 0.88:
        return "WHITE"
    if sat < 0.18:
        return "DARKGRAY" if mx < 0.55 else "GRAY"
    if delta <= 1e-6:
        return "DARKGRAY" if mx < 0.55 else "GRAY"
    if mx == r:
        hue = (60.0 * ((g - b) / delta)) % 360.0
    elif mx == g:
        hue = (60.0 * ((b - r) / delta) + 120.0) % 360.0
    else:
        hue = (60.0 * ((r - g) / delta) + 240.0) % 360.0
    if hue < 15.0 or hue >= 340.0:
        return "RED"
    if hue < 45.0:
        return "BROWN" if mx <= 0.68 else "ORANGE"
    if hue < 72.0:
        return "BROWN" if mx <= 0.55 else "YELLOW"
    if hue < 165.0:
        return "GREEN"
    if hue < 200.0:
        return "CYAN"
    if hue < 260.0:
        return "BLUE"
    if hue < 295.0:
        return "PURPLE"
    return "MAGENTA"


def _quantize_lw_mm(lw_mm: float) -> str:
    bins = (0.10, 0.15, 0.20, 0.25, 0.35, 0.50, 0.70, 1.00)
    best = min(bins, key=lambda b: abs(lw_mm - b))
    return f"{best:.2f}mm"


def _classify_dash_tag(dash: tuple[int, ...]) -> str:
    if not dash:
        return "SOLID"
    if len(dash) >= 4:
        on_dashes = dash[0::2]
        min_on = min(on_dashes)
        max_on = max(on_dashes)
        if min_on > 0 and max_on >= min_on * 1.8:
            return "DASH_DOT"
    return "DASHED"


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
    dash_tag = _classify_dash_tag(dash)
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


def _iter_content_streams(contents_obj: Any) -> Iterator[bytes]:
    """Yields decompressed PDF content stream chunks one by one without joining 40+ MB arrays in RAM."""
    if contents_obj is None:
        return
    obj = contents_obj.get_object() if isinstance(contents_obj, IndirectObject) else contents_obj
    if isinstance(obj, ArrayObject):
        for item in obj:
            try:
                chunk = item.get_object().get_data()
                if chunk:
                    yield chunk
            except Exception:
                continue
        return
    try:
        chunk = obj.get_data()
        if chunk:
            yield chunk
    except Exception:
        return


def _stream_obj_raw_size(so: Any) -> int:
    try:
        lv = so.get("/Length")
        if isinstance(lv, IndirectObject):
            lv = lv.get_object()
        if lv is not None:
            return int(lv)
    except Exception:
        pass
    raw_d = getattr(so, "_data", None)
    return len(raw_d) if isinstance(raw_d, (bytes, bytearray)) else 0


def _estimate_contents_size(contents_obj: Any) -> int:
    """Estimates compressed/uncompressed byte size of /Contents without decompressing all streams at once."""
    if contents_obj is None:
        return 0
    obj = contents_obj.get_object() if isinstance(contents_obj, IndirectObject) else contents_obj
    if isinstance(obj, ArrayObject):
        total = 0
        for item in obj:
            try:
                total += _stream_obj_raw_size(item.get_object())
            except Exception:
                continue
        return total
    return _stream_obj_raw_size(obj)


def _get_stream_bytes(contents_obj: Any) -> bytes:
    parts = list(_iter_content_streams(contents_obj))
    return b"\n".join(parts) if parts else b""


def _parse_float(tok: bytes) -> float | None:
    try:
        v = float(tok)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def parse_pdf_page_vectors(
    reader: PdfReader,
    page_index_1based: int,
    *,
    x_offset_mm: float = 0.0,
    max_items_per_page: int = 85000,
    cache_key: str | None = None,
    cache_dir: Path | None = None,
) -> PDFPageVectorData:
    """Streams a single PDF page (including Form XObjects, OCGs, and real W/W* clipping) into ExtractedGeomItems."""
    global _PDF_VECTOR_CACHE_TOTAL_ITEMS
    page = reader.pages[page_index_1based - 1]
    mb = [float(x) for x in page.mediabox]
    cb = [float(x) for x in page.cropbox]
    user_unit = float(page.get("/UserUnit", 1.0) or 1.0)
    rotate_deg = int(page.get("/Rotate", 0) or 0)

    mem_key: tuple[Any, ...] | None = None
    disk_cache_path: Path | None = None
    if cache_key:
        cb_sig = tuple(round(x, 4) for x in cb)
        mem_key = (
            _PDF_STREAM_PARSER_REV,
            cache_key,
            page_index_1based,
            cb_sig,
            round(user_unit, 6),
            rotate_deg,
            round(x_offset_mm, 4),
            max_items_per_page,
            HAS_SHAPELY,
        )
        cached_mem = _PDF_VECTOR_CACHE.get(mem_key)
        if cached_mem is not None:
            _PDF_VECTOR_CACHE.move_to_end(mem_key)
            return _clone_page_vector_data(cached_mem)
        if cache_dir is not None:
            safe_cache_dir = _ensure_private_cache_dir(cache_dir)
            if safe_cache_dir is not None:
                kh = hashlib.sha256(repr(mem_key).encode("utf-8")).hexdigest()[:24]
                disk_cache_path = safe_cache_dir / f"{_PDF_STREAM_CACHE_SCHEMA}_{kh}.bin"
                cached_disk = _load_page_vector_json(disk_cache_path)
                if cached_disk is not None:
                    if len(cached_disk.items) <= _PDF_VECTOR_CACHE_MAX_SINGLE_PAGE_ITEMS:
                        while _PDF_VECTOR_CACHE and (
                            len(_PDF_VECTOR_CACHE) >= _PDF_VECTOR_CACHE_MAX_ENTRIES
                            or _PDF_VECTOR_CACHE_TOTAL_ITEMS + len(cached_disk.items) > _PDF_VECTOR_CACHE_MAX_TOTAL_ITEMS
                        ):
                            _, evicted = _PDF_VECTOR_CACHE.popitem(last=False)
                            _PDF_VECTOR_CACHE_TOTAL_ITEMS = max(0, _PDF_VECTOR_CACHE_TOTAL_ITEMS - len(evicted.items))
                        _PDF_VECTOR_CACHE[mem_key] = cached_disk
                        _PDF_VECTOR_CACHE_TOTAL_ITEMS += len(cached_disk.items)
                    return _clone_page_vector_data(cached_disk)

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
    form_xobject_invocations = [0]
    form_xobject_bytes = [0]
    form_xobject_capped = [False]
    # Heavy CAD streams (>2MB raw) drop sub-0.18mm micro-ticks/glyph strokes during streaming for <=10s latency
    heavy_mode = False
    # Foreground-priority item pools: keep 100% of dark/chromatic electrical foreground on dense flattened sheets
    # without letting light-gray architectural xref background starve foreground strokes!
    # Also reserve a dedicated chromatic overflow slot so 120k+ dark-achromatic cross-hatch strokes can NEVER starve
    # chromatic RGB takeoff lines (fire/water/MEP/electrical).
    max_fg_items = max(max_items_per_page, 120_000) if max_items_per_page >= 85_000 else max_items_per_page
    max_bg_items = max_items_per_page
    chromatic_reserve = min(24_000, max(1, max_fg_items // 5))
    fg_entries: list[tuple[int, ExtractedGeomItem]] = []
    fg_is_chromatic: list[bool] = []
    achromatic_fg_count = 0
    chromatic_overflow: list[tuple[int, ExtractedGeomItem, bool | None]] = []
    bg_entries: list[tuple[int, ExtractedGeomItem]] = []
    emit_seq = 0
    fg_trunc_overflow = 0
    bg_trunc_overflow = 0
    glyph_cand_refs: list[tuple[bool, int, bool]] = []  # (is_bg, idx_in_pool, non_convex)
    # Hot-path caches for CTM scale and style-cluster layer names (eliminates hundreds of thousands of redundant quantizations)
    last_scale_ctm: tuple[float, float, float, float, float, float] | None = None
    last_scale_val = 1.0
    style_cache: dict[tuple[bool, tuple[float, float, float], float, str], tuple[str, str]] = {}
    has_x_offset = abs(x_offset_mm) > 1e-6

    def _next_handle(prefix: str = "P") -> str:
        nonlocal handle_seq
        handle_seq += 1
        return f"{prefix}{page_index_1based}_{handle_seq}"

    def _bg_budget_full() -> bool:
        if len(bg_entries) >= max_bg_items:
            return True
        # Once total items already fill max_items_per_page and real foreground items exist,
        # any further low-contrast gray background item is guaranteed to be trimmed at merge time;
        # skipping its Shapely allocation saves ~35 MB peak RSS with identical output.
        return len(fg_entries) >= 500 and (len(fg_entries) + len(bg_entries)) >= max_items_per_page

    def _fg_budget_full(is_chromatic: bool) -> bool:
        if len(fg_entries) < max_fg_items:
            return False
        return not (is_chromatic and len(chromatic_overflow) < min(chromatic_reserve, achromatic_fg_count))

    def _append_item(
        item: ExtractedGeomItem,
        *,
        is_bg: bool,
        is_chromatic: bool = False,
        glyph_non_conv: bool | None = None,
    ) -> bool:
        nonlocal emit_seq, fg_trunc_overflow, bg_trunc_overflow, achromatic_fg_count
        if is_bg:
            if _bg_budget_full():
                bg_trunc_overflow += 1
                return False
            emit_seq += 1
            bg_entries.append((emit_seq, item))
            if glyph_non_conv is not None:
                glyph_cand_refs.append((True, len(bg_entries) - 1, glyph_non_conv))
            return True
        if len(fg_entries) >= max_fg_items:
            if is_chromatic and len(chromatic_overflow) < min(chromatic_reserve, achromatic_fg_count):
                emit_seq += 1
                chromatic_overflow.append((emit_seq, item, glyph_non_conv))
                return True
            fg_trunc_overflow += 1
            return False
        emit_seq += 1
        fg_entries.append((emit_seq, item))
        fg_is_chromatic.append(is_chromatic)
        if not is_chromatic:
            achromatic_fg_count += 1
        if glyph_non_conv is not None:
            glyph_cand_refs.append((False, len(fg_entries) - 1, glyph_non_conv))
        # Eagerly trim guaranteed-dropped tail of bg_entries in 4096-item chunks as foreground grows,
        # preventing peak RAM from holding 110k+ live Shapely objects simultaneously on dense flattened sheets.
        if bg_entries and (len(fg_entries) + len(bg_entries)) > (max_items_per_page + 4096):
            target_bg = max(0, max_items_per_page - len(fg_entries))
            trimmed = len(bg_entries) - target_bg
            if trimmed > 0:
                del bg_entries[target_bg:]
                bg_trunc_overflow += trimmed
        return True

    def _resolve_style_layer(is_fill_only: bool, gs: _GState, lw_mm: float) -> str:
        rgb = gs.fill_rgb if is_fill_only else gs.stroke_rgb
        lw_key = 0.0 if is_fill_only else round(lw_mm, 3)
        dash_key = "" if is_fill_only else _classify_dash_tag(gs.dash)
        ckey = (is_fill_only, rgb, lw_key, dash_key)
        cached = style_cache.get(ckey)
        if cached is not None:
            return cached[0]
        lname, sig = _make_style_layer_name(
            is_fill=is_fill_only,
            stroke_rgb=gs.stroke_rgb,
            fill_rgb=gs.fill_rgb,
            lw_mm=lw_mm,
            dash=gs.dash,
        )
        style_cache[ckey] = (lname, sig)
        data.style_signatures[lname] = sig
        return lname

    def _emit_subpaths(
        subpaths: list[tuple[list[tuple[float, float]], bool]],
        op: bytes,
        gs: _GState,
        active_ocg: str | None,
    ) -> None:
        nonlocal last_scale_ctm, last_scale_val, bg_trunc_overflow, fg_trunc_overflow
        if not subpaths:
            return
        is_stroke = op in (b"S", b"s", b"B", b"B*", b"b", b"b*")
        is_fill = op in (b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*")
        # Per ISO 32000-1 Table 60, 's' (= h S) closes ONLY the current subpath (handled on push), NOT earlier open subpaths.
        force_close = op in (b"b", b"b*", b"f", b"F", b"f*", b"B", b"B*")

        # Skip invisible white fills covering whole page background
        if is_fill and not is_stroke:
            fr, fg, fb = gs.fill_rgb
            if fr > 0.88 and fg > 0.88 and fb > 0.88:
                return

        if gs.clip_empty:
            data.clipped_out_count += len(subpaths)
            return
        if is_fill and not is_stroke and gs.fill_alpha <= 0.01:
            return
        if is_stroke and not is_fill and gs.stroke_alpha <= 0.01:
            return

        cbox = gs.clip_box_mm
        cminx, cminy, cmaxx, cmaxy = cbox
        if gs.ctm is not last_scale_ctm:
            last_scale_ctm = gs.ctm
            last_scale_val = _ctm_scale(gs.ctm)
        lw_mm = gs.line_width * last_scale_val
        has_active_ocg = bool(active_ocg)
        if active_ocg:
            seen_ocgs_in_stream.add(active_ocg)

        if clip_vp_map:
            vp_key = (round(cminx), round(cminy), round(cmaxx), round(cmaxy))
            if vp_key in clip_vp_map:
                clip_vp_map[vp_key].primitive_count += len(subpaths)

        # Compound PDF filled path hole assembly (ISO 32000-1 f/f*/B/B*):
        # Check all_tiny_glyphs in pure Python FIRST so multi-ring SHX/TrueType glyphs (O, A, B, 0, 8)
        # never construct throwaway Shapely Polygons before falling through to single-subpath handling!
        if is_fill and len(subpaths) >= 2:
            all_tiny_glyphs = True
            valid_sub_count = 0
            for rpts, _cf in subpaths:
                if len(rpts) < 3:
                    continue
                valid_sub_count += 1
                if all_tiny_glyphs:
                    rx0 = rx1 = rpts[0][0]
                    ry0 = ry1 = rpts[0][1]
                    for px, py in rpts[1:]:
                        if px < rx0:
                            rx0 = px
                        elif px > rx1:
                            rx1 = px
                        if py < ry0:
                            ry0 = py
                        elif py > ry1:
                            ry1 = py
                    if (rx1 - rx0) > 4.5 or (ry1 - ry0) > 4.5:
                        all_tiny_glyphs = False
            if valid_sub_count >= 2 and not all_tiny_glyphs:
                raw_rings: list[Polygon] = []
                for rpts, _cf in subpaths:
                    if len(rpts) < 3:
                        continue
                    rx0 = rx1 = rpts[0][0]
                    ry0 = ry1 = rpts[0][1]
                    for px, py in rpts[1:]:
                        if px < rx0:
                            rx0 = px
                        elif px > rx1:
                            rx1 = px
                        if py < ry0:
                            ry0 = py
                        elif py > ry1:
                            ry1 = py
                    if (rx1 - rx0) * (ry1 - ry0) <= 1e-6:
                        continue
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
                if len(raw_rings) >= 2:
                    is_fill_only_c = is_fill and not is_stroke
                    active_rgb_c = gs.fill_rgb if is_fill_only_c else gs.stroke_rgb
                    is_bg_c = _is_low_contrast_bg_rgb(active_rgb_c)
                    is_chrom_c = (not is_bg_c) and _is_chromatic_rgb(active_rgb_c)
                    if (is_bg_c and len(bg_entries) >= max_bg_items) or (not is_bg_c and _fg_budget_full(is_chrom_c)):
                        if is_bg_c:
                            bg_trunc_overflow += len(raw_rings)
                        else:
                            fg_trunc_overflow += len(raw_rings)
                        return
                    assembled = assemble_compound_polygon(raw_rings, even_odd=(op in (b"f*", b"B*", b"b*")))
                    layer_name_c = active_ocg if (has_active_ocg and active_ocg) else _resolve_style_layer(is_fill_only_c, gs, lw_mm)
                    clip_g_c = gs.clip_poly_mm if gs.clip_poly_mm is not None else box(*cbox)
                    for ap in assembled:
                        if (is_bg_c and len(bg_entries) >= max_bg_items) or (not is_bg_c and _fg_budget_full(is_chrom_c)):
                            if is_bg_c:
                                bg_trunc_overflow += 1
                            else:
                                fg_trunc_overflow += 1
                            return
                        ab = ap.bounds
                        if ab[2] < cminx - 1e-4 or ab[0] > cmaxx + 1e-4 or ab[3] < cminy - 1e-4 or ab[1] > cmaxy + 1e-4:
                            data.clipped_out_count += 1
                            continue
                        needs_c = (
                            gs.clip_poly_mm is not None
                            or ab[0] < cminx - 1e-3
                            or ab[2] > cmaxx + 1e-3
                            or ab[1] < cminy - 1e-3
                            or ab[3] > cmaxy + 1e-3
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
                        if is_fill_only_c and out_p.area >= 0.94 * page_area_mm2:
                            continue
                        if has_x_offset:
                            out_p = _shift_geom_x(out_p, x_offset_mm)
                        h_id_c = _next_handle("PF" if is_fill else "PP")
                        gkind_c = "hatch" if is_fill_only_c else "closed_poly"
                        _append_item(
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
                            ),
                            is_bg=is_bg_c,
                            is_chromatic=is_chrom_c,
                        )
                    return

        clip_poly = gs.clip_poly_mm
        is_fill_only = is_fill and not is_stroke
        cached_layer_name: str | None = active_ocg if (has_active_ocg and active_ocg) else None
        active_rgb = gs.fill_rgb if is_fill_only else gs.stroke_rgb
        is_bg_sub = _is_low_contrast_bg_rgb(active_rgb)
        is_chrom_sub = (not is_bg_sub) and _is_chromatic_rgb(active_rgb)
        mx_c = max(active_rgb)
        mn_c = min(active_rgb)
        is_neutral_ink = (mx_c < 0.25) or ((mx_c - mn_c) / max(mx_c, 1e-4) < 0.18)

        for raw_pts, closed_flag in subpaths:
            if (is_bg_sub and len(bg_entries) >= max_bg_items) or (not is_bg_sub and _fg_budget_full(is_chrom_sub)):
                if is_bg_sub:
                    bg_trunc_overflow += 1
                else:
                    fg_trunc_overflow += 1
                return
            n_pts = len(raw_pts)
            if n_pts < 2:
                continue

            # Allocation-free bounding box in paper mm (pre-offset)
            if n_pts == 2:
                px0, py0 = raw_pts[0]
                px1, py1 = raw_pts[1]
                bminx, bmaxx = (px0, px1) if px0 <= px1 else (px1, px0)
                bminy, bmaxy = (py0, py1) if py0 <= py1 else (py1, py0)
            else:
                bminx = bmaxx = raw_pts[0][0]
                bminy = bmaxy = raw_pts[0][1]
                for px, py in raw_pts[1:]:
                    if px < bminx:
                        bminx = px
                    elif px > bmaxx:
                        bmaxx = px
                    if py < bminy:
                        bminy = py
                    elif py > bmaxy:
                        bmaxy = py
            bw = bmaxx - bminx
            bh = bmaxy - bminy

            # Fast clip-box reject
            if bmaxx < cminx - 1e-4 or bminx > cmaxx + 1e-4 or bmaxy < cminy - 1e-4 or bminy > cmaxy + 1e-4:
                data.clipped_out_count += 1
                continue

            # Ultra-fast rejection for sub-0.18mm micro-ticks on 2-3 pt paths in heavy CAD streams
            if heavy_mode and n_pts < 4 and bw < 0.18 and bh < 0.18:
                continue

            is_closed = closed_flag or force_close
            if (
                not is_closed
                and n_pts >= 4
                and math.hypot(raw_pts[-1][0] - raw_pts[0][0], raw_pts[-1][1] - raw_pts[0][1]) <= 0.05
            ):
                is_closed = True

            # Detect tiny glyph-outline paths without stealing smooth stroked arcs (pipe bends, door swings, elbows).
            is_outlined_glyph = False
            if bw <= 4.5 and bh <= 4.5 and n_pts >= 4 and is_neutral_ink:
                is_smooth_open_arc = False
                if is_stroke and not is_fill and not is_closed:
                    signs = 0  # bitmask: 1=pos, 2=neg
                    sharp_corner = False
                    for idx_p in range(1, n_pts - 1):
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
                                signs |= 1 if cross > 0 else 2
                                if signs == 3:
                                    break
                    if not sharp_corner and signs != 3:
                        is_smooth_open_arc = True

                if not is_smooth_open_arc:
                    data.micro_glyph_stroke_count += 1
                    if heavy_mode and bw <= 1.2 and bh <= 1.2:
                        continue
                    if n_pts >= 6 and (is_fill or is_closed or (bw <= 3.0 and bh <= 3.0)):
                        is_outlined_glyph = True

            # Heavy stream noise suppression: skip sub-0.18mm micro-ticks/hatch specks
            if heavy_mode and bw < 0.18 and bh < 0.18:
                continue

            if cached_layer_name is None:
                cached_layer_name = _resolve_style_layer(is_fill_only, gs, lw_mm)
            layer_name = cached_layer_name

            # Handle filled / closed polygons with lossless prefilter before GEOS/Shapely Polygon allocation
            if (is_fill or is_closed) and n_pts >= 3:
                if _fast_small_polygon_area_le_002(raw_pts, bw, bh):
                    if not is_stroke:
                        continue
                else:
                    ring = list(raw_pts)
                    if math.hypot(ring[-1][0] - ring[0][0], ring[-1][1] - ring[0][1]) > 1e-5:
                        ring.append(ring[0])
                    if len(ring) >= 4:
                        poly: Any = Polygon(ring)
                        if not poly.is_valid:
                            poly = poly.buffer(0)
                        if not poly.is_empty:
                            needs_clip = (
                                clip_poly is not None
                                or bminx < cminx - 1e-3
                                or bmaxx > cmaxx + 1e-3
                                or bminy < cminy - 1e-3
                                or bmaxy > cmaxy + 1e-3
                            )
                            if needs_clip:
                                clip_g = clip_poly if clip_poly is not None else box(*cbox)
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
                            if is_fill_only and poly.area >= 0.94 * page_area_mm2:
                                continue
                            if has_x_offset:
                                poly = _shift_geom_x(poly, x_offset_mm)
                            h_id = _next_handle("PF" if is_fill else "PP")
                            gkind = "hatch" if is_fill_only else "closed_poly"
                            p_area = float(poly.area)
                            p_len = float(poly.length)
                            g_nc: bool | None = None
                            if is_outlined_glyph:
                                _ha = float(poly.convex_hull.area)
                                _circ = (4.0 * math.pi * p_area / (p_len * p_len)) if p_len > 1e-6 else 0.0
                                _conv = (p_area / _ha) if _ha > 1e-6 else 1.0
                                g_nc = _conv < 0.90 or _circ < 0.78
                            _append_item(
                                ExtractedGeomItem(
                                    handle=h_id,
                                    root_handle=h_id,
                                    layer=layer_name,
                                    dxftype="PDF_FILL" if gkind == "hatch" else "PDF_POLY",
                                    geom_kind=gkind,
                                    geom=poly,
                                    raw_length=p_len,
                                    raw_area=p_area,
                                    is_closed=True,
                                ),
                                is_bg=is_bg_sub,
                                is_chromatic=is_chrom_sub,
                                glyph_non_conv=g_nc,
                            )
                            continue

            # Handle stroked open line / polyline / curve segments
            if is_stroke:
                # Fast path: 2-point straight segment strictly inside axis-aligned clip rect CANNOT self-intersect or clip;
                # multi-point polylines skip GEOS intersection ONLY when no clip_poly_mm is active (exact v0.0.6 parity).
                if (
                    bminx >= cminx
                    and bmaxx <= cmaxx
                    and bminy >= cminy
                    and bmaxy <= cmaxy
                    and (clip_poly is None or (n_pts == 2 and gs.clip_poly_is_rect))
                ):
                    if n_pts == 2:
                        p0, p1 = raw_pts[0], raw_pts[1]
                        slen = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
                        if slen <= 0.05:
                            continue
                        coords_out = [(p0[0] + x_offset_mm, p0[1]), (p1[0] + x_offset_mm, p1[1])] if has_x_offset else raw_pts
                        h_id = _next_handle("PL")
                        _append_item(
                            ExtractedGeomItem(
                                handle=h_id,
                                root_handle=h_id,
                                layer=layer_name,
                                dxftype="PDF_LINE",
                                geom_kind="curve_or_line",
                                geom=LineString(coords_out),
                                raw_length=slen,
                                raw_area=0.0,
                                is_closed=False,
                                open_gap_raw=0.0,
                            ),
                            is_bg=is_bg_sub,
                            is_chromatic=is_chrom_sub,
                            glyph_non_conv=True if is_outlined_glyph else None,
                        )
                        continue
                    # Multi-point open polyline strictly inside cbox with no clip_poly: compute exact length cleanly
                    slen = 0.0
                    prev_p = raw_pts[0]
                    for cur_p in raw_pts[1:]:
                        slen += math.hypot(cur_p[0] - prev_p[0], cur_p[1] - prev_p[1])
                        prev_p = cur_p
                    if slen <= 0.05:
                        continue
                    coords_out = [(p[0] + x_offset_mm, p[1]) for p in raw_pts] if has_x_offset else raw_pts
                    gap = math.hypot(raw_pts[-1][0] - raw_pts[0][0], raw_pts[-1][1] - raw_pts[0][1])
                    h_id = _next_handle("PL")
                    _append_item(
                        ExtractedGeomItem(
                            handle=h_id,
                            root_handle=h_id,
                            layer=layer_name,
                            dxftype="PDF_PATH",
                            geom_kind="open_poly",
                            geom=LineString(coords_out),
                            raw_length=slen,
                            raw_area=0.0,
                            is_closed=False,
                            open_gap_raw=gap,
                        ),
                        is_bg=is_bg_sub,
                        is_chromatic=is_chrom_sub,
                        glyph_non_conv=True if is_outlined_glyph else None,
                    )
                    continue

                # General clipped path: exact Liang-Barsky + optional non-rectangular clip_poly_mm intersection
                clipped_runs: list[list[tuple[float, float]]] = []
                cur_run: list[tuple[float, float]] = []
                for i in range(n_pts - 1):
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
                    if (is_bg_sub and len(bg_entries) >= max_bg_items) or (not is_bg_sub and _fg_budget_full(is_chrom_sub)):
                        if is_bg_sub:
                            bg_trunc_overflow += 1
                        else:
                            fg_trunc_overflow += 1
                        return
                    if clip_poly is None:
                        slen = 0.0
                        prev_p = run[0]
                        for cur_p in run[1:]:
                            slen += math.hypot(cur_p[0] - prev_p[0], cur_p[1] - prev_p[1])
                            prev_p = cur_p
                        if slen <= 0.05:
                            continue
                        shifted = [(p[0] + x_offset_mm, p[1]) for p in run] if has_x_offset else run
                        gap = math.hypot(shifted[-1][0] - shifted[0][0], shifted[-1][1] - shifted[0][1]) if len(shifted) >= 3 else 0.0
                        h_id = _next_handle("PL")
                        _append_item(
                            ExtractedGeomItem(
                                handle=h_id,
                                root_handle=h_id,
                                layer=layer_name,
                                dxftype="PDF_LINE" if len(shifted) == 2 else "PDF_PATH",
                                geom_kind="open_poly" if len(shifted) >= 3 else "curve_or_line",
                                geom=LineString(shifted),
                                raw_length=slen,
                                raw_area=0.0,
                                is_closed=False,
                                open_gap_raw=gap,
                            ),
                            is_bg=is_bg_sub,
                            is_chromatic=is_chrom_sub,
                            glyph_non_conv=True if is_outlined_glyph else None,
                        )
                        continue

                    run_ls: Any = LineString(run)
                    try:
                        run_ls = run_ls.intersection(clip_poly)
                    except Exception:
                        pass
                    ls_parts: list[LineString] = []
                    if run_ls.geom_type == "LineString":
                        ls_parts = [run_ls]
                    elif run_ls.geom_type in ("MultiLineString", "GeometryCollection"):
                        ls_parts = [sub for sub in run_ls.geoms if sub.geom_type == "LineString"]
                    for lp_part in ls_parts:
                        if (is_bg_sub and len(bg_entries) >= max_bg_items) or (not is_bg_sub and _fg_budget_full(is_chrom_sub)):
                            if is_bg_sub:
                                bg_trunc_overflow += 1
                            else:
                                fg_trunc_overflow += 1
                            return
                        slen = float(lp_part.length)
                        if slen <= 0.05:
                            continue
                        p_coords = list(lp_part.coords)
                        if has_x_offset:
                            shifted = [(p[0] + x_offset_mm, p[1]) for p in p_coords]
                            ls = LineString(shifted)
                        else:
                            shifted = p_coords
                            ls = lp_part
                        gap = math.hypot(shifted[-1][0] - shifted[0][0], shifted[-1][1] - shifted[0][1]) if len(shifted) >= 3 else 0.0
                        h_id = _next_handle("PL")
                        _append_item(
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
                            ),
                            is_bg=is_bg_sub,
                            is_chromatic=is_chrom_sub,
                            glyph_non_conv=True if is_outlined_glyph else None,
                        )

    def _run_stream(
        raw_bytes_or_iter: bytes | Iterator[bytes],
        resources: Any,
        init_gs: _GState,
        ocg_stack: list[str | None],
        depth: int = 0,
        est_total_bytes: int = 0,
    ) -> None:
        nonlocal heavy_mode, last_scale_ctm, last_scale_val, bg_trunc_overflow, fg_trunc_overflow
        if depth > 8:
            return
        if isinstance(raw_bytes_or_iter, (bytes, bytearray)):
            if not raw_bytes_or_iter:
                return
            if len(raw_bytes_or_iter) >= 2_000_000:
                heavy_mode = True
            stream_iter: Iterator[bytes] = iter((bytes(raw_bytes_or_iter),))
        else:
            if est_total_bytes >= 500_000:
                heavy_mode = True
            stream_iter = raw_bytes_or_iter

        props_ocg = _resolve_props_ocg_map(resources)
        res_obj = resources.get_object() if isinstance(resources, IndirectObject) else (resources or {})
        xobjects = res_obj.get("/XObject") if isinstance(res_obj, DictionaryObject) else None
        xobj_dict = xobjects.get_object() if xobjects is not None else None
        ext_gs_raw = res_obj.get("/ExtGState") if isinstance(res_obj, DictionaryObject) else None
        ext_gs_dict = ext_gs_raw.get_object() if ext_gs_raw is not None else None

        gs = init_gs.copy()
        m0, m1, m2, m3, m4, m5 = gs.ctm
        cminx, cminy, cmaxx, cmaxy = gs.clip_box_mm
        gs_stack: list[tuple[Any, ...]] = []
        operands: list[bytes] = []
        op_append = operands.append
        op_clear = operands.clear
        in_array = False
        array_buf: list[bytes] = []

        # Active path builder in upright paper mm
        subpaths: list[tuple[list[tuple[float, float]], bool]] = []
        cur_sub: list[tuple[float, float]] = []
        cur_pt: tuple[float, float] = (0.0, 0.0)
        pending_clip_op: bytes | None = None
        in_text_object = False
        active_ocg = next((x for x in reversed(ocg_stack) if x), None)
        path_paint_ops = _PATH_PAINT_OPS
        clip_ops = _CLIP_OPS
        hypot = math.hypot
        _float = float
        _isfinite = math.isfinite
        raw_path_ops = 0

        _TEXT_ALLOWED_OPS = frozenset(
            {
                b"BDC",
                b"BMC",
                b"EMC",
                b"RG",
                b"rg",
                b"G",
                b"g",
                b"K",
                b"k",
                b"SC",
                b"SCN",
                b"sc",
                b"scn",
                b"gs",
                b"w",
                b"d",
            }
        )

        def _extract_poly_geom(geom_in: Any) -> Any:
            if geom_in is None or geom_in.is_empty:
                return Polygon()
            if geom_in.geom_type in ("Polygon", "MultiPolygon"):
                return geom_in
            if geom_in.geom_type == "GeometryCollection":
                pparts: list[Polygon] = []
                for sub_g in geom_in.geoms:
                    if sub_g.geom_type == "Polygon" and sub_g.area > 1e-4:
                        pparts.append(sub_g)
                    elif sub_g.geom_type == "MultiPolygon":
                        for mp_sub in sub_g.geoms:
                            if mp_sub.area > 1e-4:
                                pparts.append(mp_sub)
                if not pparts:
                    return Polygon()
                return pparts[0] if len(pparts) == 1 else MultiPolygon(pparts)
            return Polygon()

        def _apply_clip_path(clip_subpaths: list[tuple[list[tuple[float, float]], bool]], clip_op: bytes) -> None:
            nonlocal cminx, cminy, cmaxx, cmaxy
            if not clip_subpaths or gs.clip_empty:
                return
            all_xs = [p[0] for sp, _ in clip_subpaths for p in sp]
            all_ys = [p[1] for sp, _ in clip_subpaths for p in sp]
            if not all_xs or not all_ys:
                return
            if not (all(_isfinite(v) for v in all_xs) and all(_isfinite(v) for v in all_ys)):
                return
            sp_minx, sp_maxx = min(all_xs), max(all_xs)
            sp_miny, sp_maxy = min(all_ys), max(all_ys)
            nx0 = max(cminx, sp_minx)
            ny0 = max(cminy, sp_miny)
            nx1 = min(cmaxx, sp_maxx)
            ny1 = min(cmaxy, sp_maxy)
            if not (nx1 > nx0 and ny1 > ny0):
                gs.clip_empty = True
                return
            clip_rings: list[Polygon] = []
            for sp_pts, _cf in clip_subpaths:
                if len(sp_pts) < 3:
                    continue
                rg = list(sp_pts)
                if hypot(rg[-1][0] - rg[0][0], rg[-1][1] - rg[0][1]) > 1e-5:
                    rg.append(rg[0])
                if len(rg) >= 4:
                    try:
                        rp: Any = Polygon(rg)
                        if not rp.is_valid:
                            rp = rp.buffer(0)
                        if rp.geom_type == "Polygon" and rp.area > 1e-6:
                            clip_rings.append(rp)
                        elif rp.geom_type == "MultiPolygon":
                            for sub_p in rp.geoms:
                                if sub_p.area > 1e-6:
                                    clip_rings.append(sub_p)
                    except Exception:
                        continue
            if not clip_rings:
                gs.clip_empty = True
                return
            if len(clip_rings) == 1:
                cpoly: Any = clip_rings[0]
            else:
                assembled_c = assemble_compound_polygon(clip_rings, even_odd=(clip_op == b"W*"))
                valid_c = [p for p in assembled_c if not p.is_empty and p.area > 1e-6]
                if not valid_c:
                    gs.clip_empty = True
                    return
                if len(valid_c) == 1:
                    cpoly = valid_c[0]
                else:
                    acc_c: Any = valid_c[0]
                    for nxt_c in valid_c[1:]:
                        acc_c = acc_c.union(nxt_c)
                    cpoly = _extract_poly_geom(acc_c)
                    if cpoly.is_empty or cpoly.area <= 1e-6:
                        gs.clip_empty = True
                        return
            gs.clip_box_mm = (nx0, ny0, nx1, ny1)
            cminx, cminy, cmaxx, cmaxy = nx0, ny0, nx1, ny1
            c_area = (nx1 - nx0) * (ny1 - ny0)
            ratio = c_area / page_area_mm2
            if 0.04 <= ratio <= 0.88:
                vkey = (round(nx0), round(ny0), round(nx1), round(ny1))
                if vkey not in clip_vp_map:
                    clip_vp_map[vkey] = PDFClipViewport(
                        bbox_mm=(round(nx0, 3), round(ny0, 3), round(nx1, 3), round(ny1, 3)),
                        area_ratio=round(ratio, 4),
                    )
            sp_aabb_area = max(1e-9, (sp_maxx - sp_minx) * (sp_maxy - sp_miny))
            is_non_rect = (
                cpoly.geom_type != "Polygon"
                or len(cpoly.interiors) > 0
                or abs(cpoly.area - sp_aabb_area) > 1e-3 * max(sp_aabb_area, 1.0)
            )
            if is_non_rect or gs.clip_poly_mm is not None:
                try:
                    prior = gs.clip_poly_mm if gs.clip_poly_mm is not None else box(nx0, ny0, nx1, ny1)
                    inter_cp = _extract_poly_geom(prior.intersection(cpoly))
                    if inter_cp.is_empty or inter_cp.area <= 1e-4:
                        gs.clip_empty = True
                    elif inter_cp.geom_type in ("Polygon", "MultiPolygon"):
                        gs.clip_poly_mm = inter_cp
                        ib = inter_cp.bounds
                        if all(_isfinite(v) for v in ib) and ib[2] > ib[0] and ib[3] > ib[1]:
                            gs.clip_box_mm = (max(nx0, ib[0]), max(ny0, ib[1]), min(nx1, ib[2]), min(ny1, ib[3]))
                            cminx, cminy, cmaxx, cmaxy = gs.clip_box_mm
                        gs.clip_poly_is_rect = (
                            inter_cp.geom_type == "Polygon"
                            and len(inter_cp.interiors) == 0
                            and abs(inter_cp.area - (ib[2] - ib[0]) * (ib[3] - ib[1])) <= 1e-6 * max(c_area, 1.0)
                            and abs(ib[0] - cminx) <= 1e-5
                            and abs(ib[1] - cminy) <= 1e-5
                            and abs(ib[2] - cmaxx) <= 1e-5
                            and abs(ib[3] - cmaxy) <= 1e-5
                        )
                except Exception:
                    pass

        def _iter_all_token_chunks() -> Iterator[list[bytes]]:
            nonlocal heavy_mode
            seen_bytes = 0
            for stream_part in stream_iter:
                seen_bytes += len(stream_part)
                if seen_bytes >= 2_000_000:
                    heavy_mode = True
                yield from _iter_token_chunks(stream_part)
                del stream_part

        for tok_chunk in _iter_all_token_chunks():
            for tok in tok_chunk:
                b0 = tok[0]
                # Fast-path digits first (~90% of CAD tokens start with '0'..'9')
                if 48 <= b0 <= 57:
                    if in_array:
                        array_buf.append(tok)
                    else:
                        op_append(tok)
                    continue
                if b0 in (45, 46, 43, 47):  # '-', '.', '+', '/'
                    if in_array:
                        array_buf.append(tok)
                    else:
                        op_append(tok)
                    continue
                if b0 == 37:  # '%' comment
                    continue
                if b0 == 40 or b0 == 60:  # '(' or '<'
                    if in_array:
                        array_buf.append(tok)
                    else:
                        op_append(tok)
                    continue
                if b0 == 91:  # '['
                    in_array = True
                    array_buf = []
                    continue
                if b0 == 93:  # ']'
                    in_array = False
                    op_append(b"[" + b" ".join(array_buf) + b"]")
                    array_buf = []
                    continue
                if in_array:
                    array_buf.append(tok)
                    continue

                # Operator!
                op = tok
                if in_text_object:
                    if op == b"ET":
                        in_text_object = False
                        if operands:
                            op_clear()
                        continue
                    if op in (b"Tj", b"TJ", b"'", b'"'):
                        data.raw_text_op_count += 1
                        if operands:
                            op_clear()
                        continue
                    if op not in _TEXT_ALLOWED_OPS:
                        if operands:
                            op_clear()
                        continue
                if op == b"l":
                    raw_path_ops += 1
                    if len(operands) >= 2:
                        try:
                            x = _float(operands[-2])
                            y = _float(operands[-1])
                            px = m0 * x + m2 * y + m4
                            py = m1 * x + m3 * y + m5
                            if _isfinite(px) and _isfinite(py):
                                pt = (px, py)
                                if not cur_sub:
                                    cur_sub = [pt]
                                else:
                                    lp = cur_sub[-1]
                                    dx = px - lp[0]
                                    dy = py - lp[1]
                                    if dx * dx + dy * dy > 1e-12:
                                        cur_sub.append(pt)
                                cur_pt = pt
                        except ValueError:
                            pass
                    op_clear()
                elif op == b"m":
                    raw_path_ops += 1
                    if len(operands) >= 2:
                        try:
                            x = _float(operands[-2])
                            y = _float(operands[-1])
                            px = m0 * x + m2 * y + m4
                            py = m1 * x + m3 * y + m5
                            if _isfinite(px) and _isfinite(py):
                                if len(cur_sub) >= 2:
                                    subpaths.append((cur_sub, False))
                                pt = (px, py)
                                cur_sub = [pt]
                                cur_pt = pt
                        except ValueError:
                            pass
                    op_clear()
                elif op == b"h":
                    if len(cur_sub) >= 2:
                        subpaths.append((cur_sub, True))
                        cur_pt = cur_sub[0]
                    cur_sub = []
                    if operands:
                        op_clear()
                elif op == b"S" and pending_clip_op is None and not subpaths and len(cur_sub) == 2 and (gs.clip_poly_mm is None or gs.clip_poly_is_rect):
                    # Ultra-fast inline path for 2-point CAD strokes (m x0 y0 l x1 y1 S)
                    p0, p1 = cur_sub[0], cur_sub[1]
                    cur_sub = []
                    if operands:
                        op_clear()
                    if gs.clip_empty:
                        data.clipped_out_count += 1
                        continue
                    if gs.stroke_alpha <= 0.01:
                        continue
                    px0, py0 = p0
                    px1, py1 = p1
                    bminx, bmaxx = (px0, px1) if px0 <= px1 else (px1, px0)
                    bminy, bmaxy = (py0, py1) if py0 <= py1 else (py1, py0)
                    if bmaxx < cminx - 1e-4 or bminx > cmaxx + 1e-4 or bmaxy < cminy - 1e-4 or bminy > cmaxy + 1e-4:
                        data.clipped_out_count += 1
                        continue
                    if heavy_mode and (bmaxx - bminx) < 0.18 and (bmaxy - bminy) < 0.18:
                        if active_ocg:
                            seen_ocgs_in_stream.add(active_ocg)
                        if clip_vp_map:
                            vp_key = (round(cminx), round(cminy), round(cmaxx), round(cmaxy))
                            if vp_key in clip_vp_map:
                                clip_vp_map[vp_key].primitive_count += 1
                        continue
                    if bminx >= cminx and bmaxx <= cmaxx and bminy >= cminy and bmaxy <= cmaxy:
                        dx = px1 - px0
                        dy = py1 - py0
                        if active_ocg:
                            seen_ocgs_in_stream.add(active_ocg)
                        if clip_vp_map:
                            vp_key = (round(cminx), round(cminy), round(cmaxx), round(cmaxy))
                            if vp_key in clip_vp_map:
                                clip_vp_map[vp_key].primitive_count += 1
                        d2 = dx * dx + dy * dy
                        if d2 <= 0.0025:
                            continue
                        is_bg_s = _is_low_contrast_bg_rgb(gs.stroke_rgb)
                        is_chrom_s = (not is_bg_s) and _is_chromatic_rgb(gs.stroke_rgb)
                        if (is_bg_s and _bg_budget_full()) or (not is_bg_s and _fg_budget_full(is_chrom_s)):
                            if is_bg_s:
                                bg_trunc_overflow += 1
                            else:
                                fg_trunc_overflow += 1
                            continue
                        if active_ocg:
                            lname_s = active_ocg
                        else:
                            if gs.ctm is not last_scale_ctm:
                                last_scale_ctm = gs.ctm
                                last_scale_val = _ctm_scale(gs.ctm)
                            lname_s = _resolve_style_layer(False, gs, gs.line_width * last_scale_val)
                        coords_s = [(px0 + x_offset_mm, py0), (px1 + x_offset_mm, py1)] if has_x_offset else [p0, p1]
                        h_id = _next_handle("PL")
                        _append_item(
                            ExtractedGeomItem(
                                handle=h_id,
                                root_handle=h_id,
                                layer=lname_s,
                                dxftype="PDF_LINE",
                                geom_kind="curve_or_line",
                                geom=LineString(coords_s),
                                raw_length=math.sqrt(d2),
                                raw_area=0.0,
                                is_closed=False,
                                open_gap_raw=0.0,
                            ),
                            is_bg=is_bg_s,
                            is_chromatic=is_chrom_s,
                        )
                    else:
                        _emit_subpaths([([p0, p1], False)], op, gs, active_ocg)
                elif op in path_paint_ops:
                    if len(cur_sub) >= 2:
                        subpaths.append((cur_sub, op in (b"s", b"b", b"b*")))
                    cur_sub = []
                    # Per ISO 32000-1 Sec. 8.5.4, paint the path FIRST under the current clip, THEN apply pending W/W* clip!
                    if op != b"n" and subpaths:
                        # Ultra-fast inline rejection for tiny <0.18mm 2-3pt hatch specks in heavy CAD streams
                        # (n_pts < 4 guarantees micro_glyph_stroke_count is unaffected -> 100% lossless!)
                        skip_tiny_heavy = False
                        if heavy_mode and pending_clip_op is None and len(subpaths) == 1 and len(subpaths[0][0]) <= 3 and not gs.clip_empty:
                            pts_h = subpaths[0][0]
                            hx0 = hx1 = pts_h[0][0]
                            hy0 = hy1 = pts_h[0][1]
                            for hpx, hpy in pts_h[1:]:
                                if hpx < hx0:
                                    hx0 = hpx
                                elif hpx > hx1:
                                    hx1 = hpx
                                if hpy < hy0:
                                    hy0 = hpy
                                elif hpy > hy1:
                                    hy1 = hpy
                            if (hx1 - hx0) < 0.18 and (hy1 - hy0) < 0.18:
                                if hx1 < cminx - 1e-4 or hx0 > cmaxx + 1e-4 or hy1 < cminy - 1e-4 or hy0 > cmaxy + 1e-4:
                                    data.clipped_out_count += 1
                                else:
                                    if active_ocg:
                                        seen_ocgs_in_stream.add(active_ocg)
                                    if clip_vp_map:
                                        vp_key = (round(cminx), round(cminy), round(cmaxx), round(cmaxy))
                                        if vp_key in clip_vp_map:
                                            clip_vp_map[vp_key].primitive_count += 1
                                skip_tiny_heavy = True
                        if not skip_tiny_heavy:
                            _emit_subpaths(subpaths, op, gs, active_ocg)
                    if pending_clip_op is not None:
                        if subpaths:
                            _apply_clip_path(subpaths, pending_clip_op)
                        pending_clip_op = None
                    subpaths = []
                    if operands:
                        op_clear()
                elif op == b"q":
                    gs_stack.append(
                        (
                            gs.ctm,
                            gs.line_width,
                            gs.dash,
                            gs.stroke_rgb,
                            gs.fill_rgb,
                            gs.fill_alpha,
                            gs.stroke_alpha,
                            gs.clip_box_mm,
                            gs.clip_poly_mm,
                            gs.clip_poly_is_rect,
                            gs.clip_empty,
                        )
                    )
                    if operands:
                        op_clear()
                elif op == b"Q":
                    if gs_stack:
                        (
                            gs.ctm,
                            gs.line_width,
                            gs.dash,
                            gs.stroke_rgb,
                            gs.fill_rgb,
                            gs.fill_alpha,
                            gs.stroke_alpha,
                            gs.clip_box_mm,
                            gs.clip_poly_mm,
                            gs.clip_poly_is_rect,
                            gs.clip_empty,
                        ) = gs_stack.pop()
                        m0, m1, m2, m3, m4, m5 = gs.ctm
                        cminx, cminy, cmaxx, cmaxy = gs.clip_box_mm
                    if operands:
                        op_clear()
                elif op == b"re":
                    raw_path_ops += 1
                    if len(operands) >= 4:
                        try:
                            rx = _float(operands[-4])
                            ry = _float(operands[-3])
                            rw = _float(operands[-2])
                            rh = _float(operands[-1])
                            if _isfinite(rx) and _isfinite(ry) and _isfinite(rw) and _isfinite(rh):
                                rx_w = rx + rw
                                ry_h = ry + rh
                                p0 = (m0 * rx + m2 * ry + m4, m1 * rx + m3 * ry + m5)
                                p1 = (m0 * rx_w + m2 * ry + m4, m1 * rx_w + m3 * ry + m5)
                                p2 = (m0 * rx_w + m2 * ry_h + m4, m1 * rx_w + m3 * ry_h + m5)
                                p3 = (m0 * rx + m2 * ry_h + m4, m1 * rx + m3 * ry_h + m5)
                                if (
                                    _isfinite(p0[0])
                                    and _isfinite(p0[1])
                                    and _isfinite(p1[0])
                                    and _isfinite(p1[1])
                                    and _isfinite(p2[0])
                                    and _isfinite(p2[1])
                                    and _isfinite(p3[0])
                                    and _isfinite(p3[1])
                                ):
                                    if len(cur_sub) >= 2:
                                        subpaths.append((cur_sub, False))
                                    subpaths.append(([p0, p1, p2, p3], True))
                                    cur_sub = []
                                    cur_pt = p0
                        except ValueError:
                            pass
                    operands.clear()
                elif op in (b"c", b"v", b"y"):
                    raw_path_ops += 1
                    if op == b"c" and len(operands) >= 6:
                        try:
                            x1 = _float(operands[-6])
                            y1 = _float(operands[-5])
                            x2 = _float(operands[-4])
                            y2 = _float(operands[-3])
                            x3 = _float(operands[-2])
                            y3 = _float(operands[-1])
                            p1 = (m0 * x1 + m2 * y1 + m4, m1 * x1 + m3 * y1 + m5)
                            p2 = (m0 * x2 + m2 * y2 + m4, m1 * x2 + m3 * y2 + m5)
                            p3 = (m0 * x3 + m2 * y3 + m4, m1 * x3 + m3 * y3 + m5)
                            if (
                                _isfinite(cur_pt[0])
                                and _isfinite(cur_pt[1])
                                and _isfinite(p1[0])
                                and _isfinite(p1[1])
                                and _isfinite(p2[0])
                                and _isfinite(p2[1])
                                and _isfinite(p3[0])
                                and _isfinite(p3[1])
                            ):
                                pts = _flatten_cubic_bezier(cur_pt, p1, p2, p3, max_sagitta_mm=0.08 if heavy_mode else 0.03)
                                if not cur_sub:
                                    cur_sub = [cur_pt]
                                cur_sub.extend(pts)
                                cur_pt = p3
                        except ValueError:
                            pass
                    elif op in (b"v", b"y") and len(operands) >= 4:
                        try:
                            xa = _float(operands[-4])
                            ya = _float(operands[-3])
                            xb = _float(operands[-2])
                            yb = _float(operands[-1])
                            qa = (m0 * xa + m2 * ya + m4, m1 * xa + m3 * ya + m5)
                            qb = (m0 * xb + m2 * yb + m4, m1 * xb + m3 * yb + m5)
                            if (
                                _isfinite(cur_pt[0])
                                and _isfinite(cur_pt[1])
                                and _isfinite(qa[0])
                                and _isfinite(qa[1])
                                and _isfinite(qb[0])
                                and _isfinite(qb[1])
                            ):
                                p1, p2, p3 = (cur_pt, qa, qb) if op == b"v" else (qa, qb, qb)
                                pts = _flatten_cubic_bezier(cur_pt, p1, p2, p3, max_sagitta_mm=0.08 if heavy_mode else 0.03)
                                if not cur_sub:
                                    cur_sub = [cur_pt]
                                cur_sub.extend(pts)
                                cur_pt = p3
                        except ValueError:
                            pass
                    operands.clear()
                elif op in clip_ops:
                    pending_clip_op = op
                    operands.clear()
                elif op == b"cm":
                    if len(operands) >= 6:
                        try:
                            a1 = _float(operands[-6])
                            b1 = _float(operands[-5])
                            c1 = _float(operands[-4])
                            d1 = _float(operands[-3])
                            e1 = _float(operands[-2])
                            f1 = _float(operands[-1])
                            if (
                                _isfinite(a1)
                                and _isfinite(b1)
                                and _isfinite(c1)
                                and _isfinite(d1)
                                and _isfinite(e1)
                                and _isfinite(f1)
                            ):
                                nm0 = a1 * m0 + b1 * m2
                                nm1 = a1 * m1 + b1 * m3
                                nm2 = c1 * m0 + d1 * m2
                                nm3 = c1 * m1 + d1 * m3
                                nm4 = e1 * m0 + f1 * m2 + m4
                                nm5 = e1 * m1 + f1 * m3 + m5
                                if (
                                    _isfinite(nm0)
                                    and _isfinite(nm1)
                                    and _isfinite(nm2)
                                    and _isfinite(nm3)
                                    and _isfinite(nm4)
                                    and _isfinite(nm5)
                                ):
                                    gs.ctm = (nm0, nm1, nm2, nm3, nm4, nm5)
                                    m0, m1, m2, m3, m4, m5 = gs.ctm
                        except ValueError:
                            pass
                    operands.clear()
                elif op == b"w":
                    if operands:
                        try:
                            lw = _float(operands[-1])
                            if _isfinite(lw) and lw >= 0.0:
                                gs.line_width = lw
                        except ValueError:
                            pass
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
                            gs.dash = tuple(nums[:6])
                    operands.clear()
                elif op == b"RG" and len(operands) >= 3:
                    try:
                        r_v, g_v, b_v = _float(operands[-3]), _float(operands[-2]), _float(operands[-1])
                        if _isfinite(r_v) and _isfinite(g_v) and _isfinite(b_v):
                            gs.stroke_rgb = (r_v, g_v, b_v)
                    except ValueError:
                        pass
                    operands.clear()
                elif op == b"rg" and len(operands) >= 3:
                    try:
                        r_v, g_v, b_v = _float(operands[-3]), _float(operands[-2]), _float(operands[-1])
                        if _isfinite(r_v) and _isfinite(g_v) and _isfinite(b_v):
                            gs.fill_rgb = (r_v, g_v, b_v)
                    except ValueError:
                        pass
                    operands.clear()
                elif op == b"G" and operands:
                    try:
                        gv = _float(operands[-1])
                        if _isfinite(gv):
                            gs.stroke_rgb = (gv, gv, gv)
                    except ValueError:
                        pass
                    operands.clear()
                elif op == b"g" and operands:
                    try:
                        gv = _float(operands[-1])
                        if _isfinite(gv):
                            gs.fill_rgb = (gv, gv, gv)
                    except ValueError:
                        pass
                    operands.clear()
                elif op == b"K" and len(operands) >= 4:
                    try:
                        c_v = _float(operands[-4])
                        m_v = _float(operands[-3])
                        y_v = _float(operands[-2])
                        k_v = _float(operands[-1])
                        if _isfinite(c_v) and _isfinite(m_v) and _isfinite(y_v) and _isfinite(k_v):
                            gs.stroke_rgb = ((1 - c_v) * (1 - k_v), (1 - m_v) * (1 - k_v), (1 - y_v) * (1 - k_v))
                    except ValueError:
                        pass
                    operands.clear()
                elif op == b"k" and len(operands) >= 4:
                    try:
                        c_v = _float(operands[-4])
                        m_v = _float(operands[-3])
                        y_v = _float(operands[-2])
                        k_v = _float(operands[-1])
                        if _isfinite(c_v) and _isfinite(m_v) and _isfinite(y_v) and _isfinite(k_v):
                            gs.fill_rgb = ((1 - c_v) * (1 - k_v), (1 - m_v) * (1 - k_v), (1 - y_v) * (1 - k_v))
                    except ValueError:
                        pass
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
                elif op == b"gs" and operands and ext_gs_dict is not None:
                    try:
                        gname = operands[-1].decode("latin-1", errors="ignore")
                        ge = ext_gs_dict.get(gname)
                        if ge is not None:
                            gobj = ge.get_object()
                            if "/LW" in gobj:
                                lw_gs = float(gobj["/LW"])
                                if _isfinite(lw_gs) and lw_gs >= 0.0:
                                    gs.line_width = lw_gs
                            if "/ca" in gobj:
                                fa_gs = float(gobj["/ca"])
                                if _isfinite(fa_gs):
                                    gs.fill_alpha = fa_gs
                            if "/CA" in gobj:
                                sa_gs = float(gobj["/CA"])
                                if _isfinite(sa_gs):
                                    gs.stroke_alpha = sa_gs
                            if "/D" in gobj:
                                d_val = gobj["/D"]
                                if isinstance(d_val, IndirectObject):
                                    d_val = d_val.get_object()
                                if isinstance(d_val, (ArrayObject, list, tuple)) and len(d_val) >= 1:
                                    d_arr = d_val[0]
                                    if isinstance(d_arr, IndirectObject):
                                        d_arr = d_arr.get_object()
                                    if isinstance(d_arr, (ArrayObject, list, tuple)):
                                        nums_d: list[int] = []
                                        for dv in d_arr:
                                            if isinstance(dv, IndirectObject):
                                                dv = dv.get_object()
                                            fv_d = float(dv)
                                            if _isfinite(fv_d) and fv_d > 0.0:
                                                nums_d.append(round(fv_d * 10))
                                        gs.dash = tuple(nums_d[:6])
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
                elif op == b"BT":
                    in_text_object = True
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
                                corners = [
                                    (m4, m5),
                                    (m0 + m4, m1 + m5),
                                    (m0 + m2 + m4, m1 + m3 + m5),
                                    (m2 + m4, m3 + m5),
                                ]
                                if all(_isfinite(p[0]) and _isfinite(p[1]) for p in corners):
                                    ix0 = min(p[0] for p in corners)
                                    iy0 = min(p[1] for p in corners)
                                    ix1 = max(p[0] for p in corners)
                                    iy1 = max(p[1] for p in corners)
                                    iw_mm = max(1e-3, ix1 - ix0)
                                    ih_mm = max(1e-3, iy1 - iy0)
                                    vec_x_mm = max(1e-3, hypot(corners[1][0] - corners[0][0], corners[1][1] - corners[0][1]))
                                    vec_y_mm = max(1e-3, hypot(corners[3][0] - corners[0][0], corners[3][1] - corners[0][1]))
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
                                if form_xobject_invocations[0] >= _MAX_FORM_XOBJECT_INVOCATIONS:
                                    if not form_xobject_capped[0]:
                                        form_xobject_capped[0] = True
                                        logging.getLogger(__name__).warning(
                                            "Page %d exceeded max Form XObject invocation cap (%d); halting further Form XObject expansion.",
                                            page_index_1based,
                                            _MAX_FORM_XOBJECT_INVOCATIONS,
                                        )
                                    fg_trunc_overflow += 1
                                elif fid not in visited_forms:
                                    visited_forms.add(fid)
                                    form_xobject_invocations[0] += 1
                                    data.form_xobject_count = form_xobject_invocations[0]
                                    form_gs = gs.copy()
                                    fmat = xobj.get("/Matrix")
                                    if fmat is not None:
                                        fm = [float(v) for v in fmat.get_object()]
                                        if len(fm) == 6 and all(_isfinite(v) for v in fm):
                                            new_fctm = _mul_ctm((fm[0], fm[1], fm[2], fm[3], fm[4], fm[5]), form_gs.ctm)
                                            if all(_isfinite(v) for v in new_fctm):
                                                form_gs.ctm = new_fctm
                                    fbbox = xobj.get("/BBox")
                                    if fbbox is not None:
                                        fb = [float(v) for v in fbbox.get_object()]
                                        if len(fb) == 4 and all(_isfinite(v) for v in fb):
                                            fc = [
                                                _apply_ctm(form_gs.ctm, fb[0], fb[1]),
                                                _apply_ctm(form_gs.ctm, fb[2], fb[1]),
                                                _apply_ctm(form_gs.ctm, fb[2], fb[3]),
                                                _apply_ctm(form_gs.ctm, fb[0], fb[3]),
                                            ]
                                            if all(_isfinite(p[0]) and _isfinite(p[1]) for p in fc):
                                                fc_minx = min(p[0] for p in fc)
                                                fc_miny = min(p[1] for p in fc)
                                                fc_maxx = max(p[0] for p in fc)
                                                fc_maxy = max(p[1] for p in fc)
                                                fx0 = max(form_gs.clip_box_mm[0], fc_minx)
                                                fy0 = max(form_gs.clip_box_mm[1], fc_miny)
                                                fx1 = min(form_gs.clip_box_mm[2], fc_maxx)
                                                fy1 = min(form_gs.clip_box_mm[3], fc_maxy)
                                                if fx1 > fx0 and fy1 > fy0:
                                                    prior_box_f = form_gs.clip_box_mm
                                                    form_gs.clip_box_mm = (fx0, fy0, fx1, fy1)
                                                    fc_aabb_area = max(1e-9, (fc_maxx - fc_minx) * (fc_maxy - fc_miny))
                                                    try:
                                                        fpoly: Any = Polygon(fc)
                                                        if not fpoly.is_valid:
                                                            fpoly = fpoly.buffer(0)
                                                        is_rot_form = abs(fpoly.area - fc_aabb_area) > 1e-3 * max(fc_aabb_area, 1.0)
                                                        if is_rot_form or form_gs.clip_poly_mm is not None:
                                                            prior_f = (
                                                                form_gs.clip_poly_mm
                                                                if form_gs.clip_poly_mm is not None
                                                                else box(*prior_box_f)
                                                            )
                                                            inter_fp = _extract_poly_geom(prior_f.intersection(fpoly))
                                                            if inter_fp.is_empty or inter_fp.area <= 1e-4:
                                                                form_gs.clip_empty = True
                                                            elif inter_fp.geom_type in ("Polygon", "MultiPolygon"):
                                                                form_gs.clip_poly_mm = inter_fp
                                                                ib_f = inter_fp.bounds
                                                                if all(_isfinite(v) for v in ib_f) and ib_f[2] > ib_f[0] and ib_f[3] > ib_f[1]:
                                                                    form_gs.clip_box_mm = (
                                                                        max(fx0, ib_f[0]),
                                                                        max(fy0, ib_f[1]),
                                                                        min(fx1, ib_f[2]),
                                                                        min(fy1, ib_f[3]),
                                                                    )
                                                                form_gs.clip_poly_is_rect = False
                                                    except Exception:
                                                        pass
                                                else:
                                                    form_gs.clip_empty = True
                                    if not form_gs.clip_empty:
                                        form_res = xobj.get("/Resources") or resources
                                        try:
                                            form_bytes = xobj.get_data()
                                        except Exception:
                                            form_bytes = b""
                                        if form_xobject_bytes[0] + len(form_bytes) > _MAX_FORM_XOBJECT_DECODED_BYTES:
                                            if not form_xobject_capped[0]:
                                                form_xobject_capped[0] = True
                                                logging.getLogger(__name__).warning(
                                                    "Page %d exceeded max cumulative Form XObject stream budget (%d bytes).",
                                                    page_index_1based,
                                                    _MAX_FORM_XOBJECT_DECODED_BYTES,
                                                )
                                            fg_trunc_overflow += 1
                                        else:
                                            form_xobject_bytes[0] += len(form_bytes)
                                            _run_stream(form_bytes, form_res, form_gs, list(ocg_stack), depth=depth + 1)
                                    visited_forms.discard(fid)
                    operands.clear()
                else:
                    if operands:
                        op_clear()
        data.raw_path_op_count += raw_path_ops

    init_gs = _GState(
        ctm=page_to_mm,
        clip_box_mm=(0.0, 0.0, paper_w_mm, paper_h_mm),
    )
    contents_ref = page.get("/Contents")
    est_bytes = _estimate_contents_size(contents_ref)
    _run_stream(_iter_content_streams(contents_ref), page.get("/Resources"), init_gs, [], est_total_bytes=est_bytes)

    # Displace redundant tail achromatic strokes with any reserved chromatic foreground overflow items so dense
    # dark cross-hatching can never starve chromatic MEP/fire/electrical takeoff lines while respecting max_fg_items.
    if chromatic_overflow:
        evict_need = len(chromatic_overflow)
        evict_indices: set[int] = set()
        for idx_f in range(len(fg_entries) - 1, -1, -1):
            if not fg_is_chromatic[idx_f]:
                evict_indices.add(idx_f)
                if len(evict_indices) >= evict_need:
                    break
        if evict_indices:
            new_fg: list[tuple[int, ExtractedGeomItem]] = []
            old_to_new_fg: dict[int, int] = {}
            for idx_f, entry in enumerate(fg_entries):
                if idx_f not in evict_indices:
                    old_to_new_fg[idx_f] = len(new_fg)
                    new_fg.append(entry)
            remapped_glyphs: list[tuple[bool, int, bool]] = []
            for is_b_g, p_idx_g, nc_g in glyph_cand_refs:
                if is_b_g:
                    remapped_glyphs.append((True, p_idx_g, nc_g))
                elif p_idx_g in old_to_new_fg:
                    remapped_glyphs.append((False, old_to_new_fg[p_idx_g], nc_g))
            glyph_cand_refs = remapped_glyphs
            fg_entries = new_fg
            fg_trunc_overflow += len(evict_indices)
            for seq_c, item_c, nc_c in chromatic_overflow[: len(evict_indices)]:
                fg_entries.append((seq_c, item_c))
                if nc_c is not None:
                    glyph_cand_refs.append((False, len(fg_entries) - 1, nc_c))
        chromatic_overflow.clear()
    fg_is_chromatic.clear()

    # Foreground-Priority Merge:
    # - Whenever len(fg) + len(bg) <= max_items_per_page (100% of normal drawings), preserve EVERY item in exact
    #   original emission order (0.000000% parity on all 48 corpus PDFs).
    # - On dense flattened sheets exceeding max_items_per_page (e.g. 3M+ segment lighting PDFs with heavy light-gray
    #   architectural xrefs), keep 100% of dark/chromatic foreground strokes and fill remaining budget with background.
    n_fg = len(fg_entries)
    n_bg = len(bg_entries)
    if n_fg + n_bg <= max_items_per_page:
        keep_bg = n_bg
        bg_dropped = 0
    else:
        keep_bg = max(0, max_items_per_page - n_fg)
        bg_dropped = n_bg - keep_bg

    # Build final ordered item list and remap glyph candidate indices cleanly
    kept_bg_entries = bg_entries[:keep_bg] if keep_bg < n_bg else bg_entries
    merged_tagged: list[tuple[int, bool, int, ExtractedGeomItem]] = [
        (seq, False, idx_f, it) for idx_f, (seq, it) in enumerate(fg_entries)
    ] + [
        (seq, True, idx_b, it) for idx_b, (seq, it) in enumerate(kept_bg_entries)
    ]
    merged_tagged.sort(key=lambda t: t[0])

    data.items = [t[3] for t in merged_tagged]
    data.foreground_item_count = n_fg
    data.background_item_count = keep_bg
    data.foreground_truncated_count = fg_trunc_overflow
    data.background_truncated_count = bg_dropped + bg_trunc_overflow
    # Report truncated_count strictly for foreground truncation (or pure-background sheets with 0 foreground)
    data.truncated_count = fg_trunc_overflow if n_fg > 0 else (bg_dropped + bg_trunc_overflow)

    glyph_cand_indices: list[tuple[int, bool]] = []
    if glyph_cand_refs:
        ref_to_final: dict[tuple[bool, int], int] = {
            (t[1], t[2]): final_idx for final_idx, t in enumerate(merged_tagged)
        }
        for is_b, p_idx, non_conv in glyph_cand_refs:
            f_idx = ref_to_final.get((is_b, p_idx))
            if f_idx is not None:
                glyph_cand_indices.append((f_idx, non_conv))
    fg_entries.clear()
    bg_entries.clear()
    glyph_cand_refs.clear()
    del kept_bg_entries, merged_tagged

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
    if mem_key is not None:
        if disk_cache_path is not None:
            _save_page_vector_json(disk_cache_path, data)
        if len(data.items) <= _PDF_VECTOR_CACHE_MAX_SINGLE_PAGE_ITEMS:
            while _PDF_VECTOR_CACHE and (
                len(_PDF_VECTOR_CACHE) >= _PDF_VECTOR_CACHE_MAX_ENTRIES
                or _PDF_VECTOR_CACHE_TOTAL_ITEMS + len(data.items) > _PDF_VECTOR_CACHE_MAX_TOTAL_ITEMS
            ):
                _, evicted = _PDF_VECTOR_CACHE.popitem(last=False)
                _PDF_VECTOR_CACHE_TOTAL_ITEMS = max(0, _PDF_VECTOR_CACHE_TOTAL_ITEMS - len(evicted.items))
            _PDF_VECTOR_CACHE[mem_key] = _clone_page_vector_data(data)
            _PDF_VECTOR_CACHE_TOTAL_ITEMS += len(data.items)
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
