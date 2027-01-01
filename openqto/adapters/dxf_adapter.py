"""Unified DWG/DXF Adapter emitting CanonicalInspection, DefectReport, and DrawingIntelligence."""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any

import ezdxf
from ezdxf import recover as ezrecover

from .. import __version__
from .._geom_compat import HAS_SHAPELY, LineString, MultiLineString, MultiPolygon, Point, Polygon, STRtree, unary_union
from ..arabic_text import safe_cad_identifier
from ..converter import (
    ConversionResult,
    build_entity_loss_message,
    compute_dropped_entities,
    ensure_dxf,
)
from ..geometry_ops import (
    ExtractedGeomItem,
    analyze_and_deduplicate_lines,
    compute_paired_wall_centerlines,
    detect_hatch_boundary_duplicates,
    entity_to_geometry,
    expand_insert_recursive,
    extract_xclip_polygon,
)
from ..intelligence import (
    INSUNITS_MAP,
    DecodedTextEntity,
    build_drawing_intelligence,
    detect_views_and_clusters,
    extract_all_texts,
)
from ..models import (
    CanonicalInspection,
    DefectItem,
    LayerOrClassProfile,
    LayerRoleHint,
)
from .base import BaseQTOAdapter, compute_sha256

ANNOTATION_OR_ENTOURAGE_LAYER_RE = re.compile(
    r"(?:^defpoints$|dim|dims|anno|text|txt|note|title|border|frame|grid|axis|axes|sect|"
    r"elev(?:ation)?[\-_ ]?(?:mark|tag|sym|symb|anno|datum|lvl|level|text|txt|note|callout)|"
    r"symb|legend|north|tag|viewport|vport|ceco\.net|car|vehicle|people|person|entourage|"
    r"محاور|أبعاد|ابعاد|نصوص|جدول)",
    re.IGNORECASE,
)
CRYPTIC_LAYER_RE = re.compile(
    r"^(?:0|layer\s*\d+|misc|a[\-_]?misc|temp|tmp|default|new\s*layer|\d+|[_a-z]{1,2}\d*)$",
    re.IGNORECASE,
)

_DXF_GEOM_CACHE_SCHEMA = "dxf_geom_cache_v1"
_MEM_DXF_CACHE: dict[str, tuple[list[ExtractedGeomItem], list[ExtractedGeomItem], list[DecodedTextEntity], dict[str, int]]] = {}


def _resolve_private_geom_cache_dir(cache_dir: Path | None) -> Path | None:
    """Resolves a verified, UID-scoped private 0o700 geometry cache directory, rejecting symlinks or foreign owners."""
    uid = os.getuid() if hasattr(os, "getuid") else None
    try:
        if cache_dir is not None:
            base = Path(cache_dir)
            if base.is_symlink():
                return None
            base.mkdir(parents=True, exist_ok=True)
            target = base / "geom"
        else:
            uid_tag = str(uid) if uid is not None else "local"
            root = Path(tempfile.gettempdir()) / f"openqto_cache_{uid_tag}"
            if root.is_symlink():
                return None
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if uid is not None and root.stat().st_uid != uid:
                return None
            try:
                os.chmod(root, 0o700)
            except OSError:
                pass
            target = root / "geom"

        if target.is_symlink():
            return None
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        if uid is not None and target.stat().st_uid != uid:
            return None
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
        return target
    except Exception:
        return None


def _serialize_geom_json(geom: Any) -> dict[str, Any] | None:
    if geom is None or getattr(geom, "is_empty", False):
        return None
    gt = geom.geom_type
    if gt == "Point":
        return {"t": "Pt", "c": [float(geom.x), float(geom.y)]}
    if gt == "LineString":
        return {"t": "L", "c": [[float(x), float(y)] for x, y in geom.coords]}
    if gt == "MultiLineString":
        return {"t": "ML", "ls": [[[float(x), float(y)] for x, y in ls.coords] for ls in geom.geoms]}
    if gt == "Polygon":
        return {
            "t": "P",
            "e": [[float(x), float(y)] for x, y in geom.exterior.coords],
            "h": [[[float(x), float(y)] for x, y in r.coords] for r in geom.interiors],
        }
    if gt == "MultiPolygon":
        return {
            "t": "MP",
            "p": [
                {
                    "e": [[float(x), float(y)] for x, y in p.exterior.coords],
                    "h": [[[float(x), float(y)] for x, y in r.coords] for r in p.interiors],
                }
                for p in geom.geoms
            ],
        }
    if gt == "GeometryCollection":
        subs = [s for s in (_serialize_geom_json(sub) for sub in geom.geoms) if s is not None]
        return {"t": "GC", "g": subs} if subs else None
    return None


def _deserialize_geom_json(payload: dict[str, Any] | None) -> Any:
    if not payload or not isinstance(payload, dict):
        return None
    t = payload.get("t")
    if t == "Pt":
        c = payload["c"]
        return Point(float(c[0]), float(c[1]))
    if t == "L":
        return LineString([(float(x), float(y)) for x, y in payload["c"]])
    if t == "ML":
        return MultiLineString([[(float(x), float(y)) for x, y in ls] for ls in payload["ls"]])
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
    if t == "GC":
        parts = [g for g in (_deserialize_geom_json(sub) for sub in payload.get("g", [])) if g is not None]
        if not parts:
            return None
        if HAS_SHAPELY:
            from shapely.geometry import GeometryCollection  # type: ignore[import-not-found]

            return GeometryCollection(parts)
        return unary_union(parts)
    return None


def _serialize_item_json(it: ExtractedGeomItem) -> dict[str, Any]:
    out: dict[str, Any] = {
        "h": it.handle,
        "rh": it.root_handle,
        "l": it.layer,
        "dt": it.dxftype,
        "gk": it.geom_kind,
        "g": _serialize_geom_json(it.geom),
        "rl": float(it.raw_length),
        "ra": float(it.raw_area),
        "cl": bool(it.is_closed),
        "og": float(it.open_gap_raw),
    }
    if it.block_name:
        out["bn"] = it.block_name
    if it.effective_block_name:
        out["ebn"] = it.effective_block_name
    if it.block_scale != (1.0, 1.0, 1.0):
        out["bs"] = [float(it.block_scale[0]), float(it.block_scale[1]), float(it.block_scale[2])]
    if it.was_xclipped:
        out["xc"] = True
    if it.attributes:
        out["at"] = dict(it.attributes)
    return out


def _deserialize_item_json(raw: dict[str, Any]) -> ExtractedGeomItem:
    bs_raw = raw.get("bs")
    bscale = (float(bs_raw[0]), float(bs_raw[1]), float(bs_raw[2])) if bs_raw and len(bs_raw) == 3 else (1.0, 1.0, 1.0)
    return ExtractedGeomItem(
        handle=str(raw["h"]),
        root_handle=str(raw.get("rh", raw["h"])),
        layer=str(raw["l"]),
        dxftype=str(raw["dt"]),
        geom_kind=str(raw["gk"]),
        geom=_deserialize_geom_json(raw.get("g")),
        raw_length=float(raw.get("rl", 0.0)),
        raw_area=float(raw.get("ra", 0.0)),
        is_closed=bool(raw.get("cl", False)),
        open_gap_raw=float(raw.get("og", 0.0)),
        block_name=str(raw.get("bn", "")),
        effective_block_name=str(raw.get("ebn", "")),
        block_scale=bscale,
        was_xclipped=bool(raw.get("xc", False)),
        attributes={str(k): str(v) for k, v in (raw.get("at") or {}).items()},
    )


def _save_dxf_geom_cache_json(
    cache_path: Path,
    items: list[ExtractedGeomItem],
    block_refs: list[ExtractedGeomItem],
    texts: list[DecodedTextEntity],
    enc_stats: dict[str, int],
) -> None:
    payload = {
        "schema": _DXF_GEOM_CACHE_SCHEMA,
        "items": [_serialize_item_json(it) for it in items],
        "block_refs": [_serialize_item_json(br) for br in block_refs],
        "texts": [
            {
                "h": t.handle,
                "l": t.layer,
                "t": t.text,
                "x": float(t.x),
                "y": float(t.y),
                "ht": float(t.height),
                "ir": bool(t.is_readable),
                "ia": bool(t.is_arabic),
                "em": t.encoding_method,
            }
            for t in texts
        ],
        "enc_stats": {str(k): int(v) for k, v in enc_stats.items()},
    }
    tmp_path = cache_path.with_name(f"{cache_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        tmp_path.replace(cache_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass


def _load_dxf_geom_cache_json(
    cache_path: Path,
) -> tuple[list[ExtractedGeomItem], list[ExtractedGeomItem], list[DecodedTextEntity], dict[str, int]] | None:
    try:
        if not cache_path.is_file() or cache_path.is_symlink():
            return None
        if hasattr(os, "getuid") and cache_path.stat().st_uid != os.getuid():
            return None
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("schema") != _DXF_GEOM_CACHE_SCHEMA:
            return None
        items = [_deserialize_item_json(it) for it in raw.get("items", [])]
        block_refs = [_deserialize_item_json(br) for br in raw.get("block_refs", [])]
        texts = [
            DecodedTextEntity(
                handle=str(t["h"]),
                layer=str(t["l"]),
                text=str(t["t"]),
                x=float(t["x"]),
                y=float(t["y"]),
                height=float(t["ht"]),
                is_readable=bool(t["ir"]),
                is_arabic=bool(t["ia"]),
                encoding_method=str(t["em"]),
            )
            for t in raw.get("texts", [])
        ]
        enc_stats = {str(k): int(v) for k, v in (raw.get("enc_stats") or {}).items()}
        return items, block_refs, texts, enc_stats
    except Exception:
        return None


def classify_layer_role_hint(
    layer_name: str,
    is_xref: bool,
    entity_types: dict[str, int],
    geom_count: int,
) -> LayerRoleHint:
    if is_xref or "|" in layer_name:
        return "XREF_BACKGROUND"
    if ANNOTATION_OR_ENTOURAGE_LAYER_RE.search(layer_name):
        return "CANDIDATE_ANNOTATION"
    non_anno = sum(
        cnt for et, cnt in entity_types.items()
        if et not in ("TEXT", "MTEXT", "DIMENSION", "LEADER", "MULTILEADER")
    )
    if non_anno == 0 and entity_types:
        return "CANDIDATE_ANNOTATION"
    if CRYPTIC_LAYER_RE.match(layer_name.strip()):
        return "AMBIGUOUS"
    if geom_count > 0:
        return "CANDIDATE_TAKEOFF"
    return "AMBIGUOUS"


def _stats_summary(values: list[float]) -> dict[str, float]:
    if not values:
        return {}
    s = sorted(values)
    n = len(s)
    return {
        "count": float(n),
        "sum": round(sum(s), 4),
        "min": round(s[0], 4),
        "p50": round(s[n // 2], 4),
        "p90": round(s[min(n - 1, int(n * 0.9))], 4),
        "max": round(s[-1], 4),
    }


class DXFAdapter(BaseQTOAdapter):
    """Deterministic DWG/DXF parser, defect scanner, and geometric extraction adapter."""

    def __init__(self, source_path: Path, cache_dir: Path | None = None) -> None:
        self.source_path = Path(source_path).resolve()
        self.cache_dir = cache_dir
        self._sha256: str | None = None
        self._conv: ConversionResult | None = None
        self._doc: ezdxf.document.Drawing | None = None
        self._items: list[ExtractedGeomItem] = []
        self._block_refs: list[ExtractedGeomItem] = []
        self._texts: list[DecodedTextEntity] = []
        self._encoding_stats: dict[str, int] = {}
        self._recover_errors: list[str] = []
        self._loaded_sagitta_key: str | None = None

    @property
    def sha256(self) -> str:
        if self._sha256 is None:
            self._sha256 = compute_sha256([self.source_path])
        return self._sha256

    def load_document(self) -> tuple[ezdxf.document.Drawing, ConversionResult]:
        if self._doc is not None and self._conv is not None:
            return self._doc, self._conv

        conv = ensure_dxf(self.source_path, cache_dir=self.cache_dir)
        self._conv = conv
        try:
            doc = ezdxf.readfile(str(conv.dxf_path), errors="surrogateescape")
        except Exception:
            doc, auditor = ezrecover.readfile(str(conv.dxf_path))
            self._recover_errors = [safe_cad_identifier(err) for err in auditor.errors[:20]]
        self._doc = doc
        return doc, conv

    def _should_expand_block_geometry(
        self,
        doc: ezdxf.document.Drawing,
        entity: Any,
        total_msp_count: int,
        block_def_sizes: dict[str, int],
    ) -> bool:
        """Determines whether an INSERT should explode internal geometry vs count as a discrete component block."""
        raw_bname = str(entity.dxf.get("name", ""))
        bsize = block_def_sizes.get(raw_bname, 0)
        if bsize == 0:
            return False

        # 1. Always expand XCLIPped blocks so clipped area/length math is exact
        if extract_xclip_polygon(doc, entity) is not None:
            return True

        # 2. Always expand master container blocks when Model Space wraps the plan inside a few top-level blocks
        if total_msp_count <= 30 and bsize >= 15:
            return True

        # 3. Expand non-uniformly scaled geometric blocks with modest primitive count (e.g., parametric slabs/panels)
        sx = float(entity.dxf.get("xscale", 1.0))
        sy = float(entity.dxf.get("yscale", 1.0))
        # Otherwise treat as a countable component block (Doors, Windows, Fixtures, Columns, Furniture, Trees)
        return abs(abs(sx) - abs(sy)) > 1e-3 and bsize <= 40

    def extract_entities(
        self, max_sagitta_m: float = 0.001
    ) -> tuple[list[ExtractedGeomItem], list[ExtractedGeomItem], list[DecodedTextEntity]]:
        sag_tag = f"{round(float(max_sagitta_m), 6):.6f}"
        if (self._items or self._texts) and self._loaded_sagitta_key == sag_tag:
            return self._items, self._block_refs, self._texts

        geom_tag = "shp" if HAS_SHAPELY else "pure"
        key = f"{geom_tag}:{sag_tag}:{self.sha256}"
        if key in _MEM_DXF_CACHE:
            self._items, self._block_refs, self._texts, self._encoding_stats = _MEM_DXF_CACHE[key]
            self._loaded_sagitta_key = sag_tag
            return self._items, self._block_refs, self._texts

        cache_root = _resolve_private_geom_cache_dir(self.cache_dir)
        cache_path = cache_root / f"dxf4_{geom_tag}_{sag_tag}_{self.sha256[:24]}.json" if cache_root is not None else None
        if cache_path is not None:
            cached = _load_dxf_geom_cache_json(cache_path)
            if cached is not None:
                self._items, self._block_refs, self._texts, self._encoding_stats = cached
                self._loaded_sagitta_key = sag_tag
                _MEM_DXF_CACHE[key] = cached
                return self._items, self._block_refs, self._texts

        doc, _ = self.load_document()
        msp = doc.modelspace()
        total_msp = len(msp)
        insunits = int(doc.header.get("$INSUNITS", 0) or 0)
        _, header_scale = INSUNITS_MAP.get(insunits, ("Unitless", None))
        est_scale = header_scale if (header_scale and header_scale > 0) else 1.0
        sagitta_raw = max(1e-4, max_sagitta_m / est_scale)

        block_def_sizes: dict[str, int] = {}
        for blk in doc.blocks:
            try:
                block_def_sizes[blk.name] = len(blk)
            except Exception:
                block_def_sizes[blk.name] = 0

        items: list[ExtractedGeomItem] = []
        block_refs: list[ExtractedGeomItem] = []

        for entity in msp:
            et = entity.dxftype()
            if et == "INSERT":
                expand_geom = self._should_expand_block_geometry(doc, entity, total_msp, block_def_sizes)
                row_cnt = max(1, int(entity.dxf.get("row_count", 1) or 1))
                col_cnt = max(1, int(entity.dxf.get("column_count", 1) or 1))
                is_minsert = (row_cnt * col_cnt) > 1 and (row_cnt * col_cnt) <= 10000 and hasattr(entity, "multi_insert")
                if is_minsert:
                    parent_handle = safe_cad_identifier(entity.dxf.get("handle", "")) or "MINSERT"
                    for m_idx, sub_ins in enumerate(entity.multi_insert(), start=1):
                        children, bref = expand_insert_recursive(
                            doc=doc,
                            insert=sub_ins,
                            max_sagitta_raw=sagitta_raw,
                            max_depth=4 if expand_geom else 0,
                            root_handle=parent_handle,
                        )
                        bref.handle = f"{parent_handle}_M{m_idx}"
                        block_refs.append(bref)
                        if expand_geom:
                            for ch in children:
                                if ch.geom_kind == "block_ref":
                                    block_refs.append(ch)
                                else:
                                    items.append(ch)
                else:
                    children, bref = expand_insert_recursive(
                        doc=doc,
                        insert=entity,
                        max_sagitta_raw=sagitta_raw,
                        max_depth=4 if expand_geom else 0,
                    )
                    block_refs.append(bref)
                    if expand_geom:
                        for ch in children:
                            if ch.geom_kind == "block_ref":
                                block_refs.append(ch)
                            else:
                                items.append(ch)
            else:
                geom_item = entity_to_geometry(entity, max_sagitta_raw=sagitta_raw)
                if geom_item is not None:
                    items.append(geom_item)

        texts, enc_stats = extract_all_texts(doc)
        for t in texts:
            t.layer = safe_cad_identifier(t.layer)
            t.handle = safe_cad_identifier(t.handle)

        self._items = items
        self._block_refs = block_refs
        self._texts = texts
        self._encoding_stats = enc_stats
        self._loaded_sagitta_key = sag_tag

        payload = (items, block_refs, texts, enc_stats)
        if len(items) <= 150000:
            _MEM_DXF_CACHE[key] = payload
            if cache_path is not None:
                _save_dxf_geom_cache_json(cache_path, items, block_refs, texts, enc_stats)

        return items, block_refs, texts

    def _scan_xrefs(self, doc: ezdxf.document.Drawing) -> tuple[list[dict[str, Any]], list[DefectItem]]:
        xrefs: list[dict[str, Any]] = []
        defects: list[DefectItem] = []
        base_dir = self.source_path.parent

        for blk in doc.blocks:
            blk_ent = getattr(blk, "block", None)
            if getattr(blk, "is_xref", False) or getattr(blk, "is_xref_overlay", False) or getattr(blk_ent, "is_xref", False) or getattr(blk_ent, "is_xref_overlay", False):
                bname = safe_cad_identifier(blk.name)
                raw_xref_path = safe_cad_identifier((blk.block.dxf.get("xref_path", "") if getattr(blk, "block", None) is not None else "") or "")
                norm_rel = raw_xref_path.replace("\\", "/")
                cand_paths = [
                    Path(norm_rel),
                    base_dir / norm_rel,
                    base_dir / Path(norm_rel).name,
                ]
                resolved_path = next((str(cp.resolve()) for cp in cand_paths if raw_xref_path and cp.exists()), None)
                is_resolved = resolved_path is not None
                xrefs.append({
                    "block_name": bname,
                    "xref_path": raw_xref_path,
                    "is_overlay": bool(getattr(blk, "is_xref_overlay", False) or getattr(blk_ent, "is_xref_overlay", False)),
                    "resolved": is_resolved,
                    "resolved_local_path": resolved_path,
                })
                if not is_resolved:
                    defects.append(
                        DefectItem(
                            code="MISSING_XREF",
                            severity="HIGH",
                            category="XREF",
                            message=(
                                f"Unresolved external reference '{bname}' (path: '{raw_xref_path}'). "
                                "Requires explicit acknowledge_missing_xrefs=true in mapping.json."
                            ),
                            layer_or_class=bname,
                            metrics={"xref_path": raw_xref_path},
                        )
                    )
        return xrefs, defects

    def inspect(self) -> CanonicalInspection:
        doc, conv = self.load_document()
        items, block_refs, texts = self.extract_entities()
        msp = doc.modelspace()
        sha = self.sha256

        min_x, min_y = float("inf"), float("inf")
        max_x, max_y = float("-inf"), float("-inf")
        for it in (items + block_refs):
            if it.geom is not None and not it.geom.is_empty:
                b = it.geom.bounds
                if all(math.isfinite(v) for v in b):
                    min_x = min(min_x, b[0])
                    min_y = min(min_y, b[1])
                    max_x = max(max_x, b[2])
                    max_y = max(max_y, b[3])
        for t in texts:
            if math.isfinite(t.x) and math.isfinite(t.y):
                min_x = min(min_x, t.x)
                min_y = min(min_y, t.y)
                max_x = max(max_x, t.x)
                max_y = max(max_y, t.y)

        extents = [round(min_x, 4), round(min_y, 4), round(max_x, 4), round(max_y, 4)] if math.isfinite(min_x) else [0.0, 0.0, 0.0, 0.0]

        insunits = int(doc.header.get("$INSUNITS", 0) or 0)
        views = detect_views_and_clusters(doc, items, texts, extents, source_name=self.source_path.stem)
        intel = build_drawing_intelligence(doc, items, texts, views, extents, insunits)

        from ..electrical import enrich_electrical_schedules

        # Expose CAD block ATTRIB tags deterministically in inspection.json
        all_block_attrs: list[dict[str, Any]] = []
        for br in block_refs:
            if br.attributes:
                pos = [round(float(br.geom.x), 3), round(float(br.geom.y), 3)] if br.geom is not None else [0.0, 0.0]
                all_block_attrs.append(
                    {
                        "handle": br.handle,
                        "layer": br.layer,
                        "block_name": br.effective_block_name or br.block_name,
                        "position": pos,
                        "attributes": dict(br.attributes),
                    }
                )
        intel.block_attributes = all_block_attrs[:5000]

        defects: list[DefectItem] = []
        defects.extend(enrich_electrical_schedules(intel.schedules))
        xrefs, xref_defects = self._scan_xrefs(doc)
        defects.extend(xref_defects)

        if self._recover_errors:
            defects.append(
                DefectItem(
                    code="DXF_SYNTAX_RECOVERED",
                    severity="MEDIUM",
                    category="SYNTAX",
                    message=f"Recovered {len(self._recover_errors)} malformed DXF records via ezdxf.recover.",
                    metrics={"sample_errors": self._recover_errors[:5]},
                )
            )

        if insunits == 0 or intel.unit_evidence.get("header_scale_to_m") is None:
            defects.append(
                DefectItem(
                    code="UNITLESS_DRAWING",
                    severity="HIGH",
                    category="UNITS",
                    message=(
                        f"Drawing header has $INSUNITS = {insunits} ({intel.unit_evidence.get('insunits_name', 'Unitless')}). "
                        "Engineer or grounded Drawing Intelligence must explicitly confirm unit_scale_to_m before calculation."
                    ),
                    metrics=intel.unit_evidence,
                )
            )
        elif intel.unit_evidence.get("suspected_header_mismatch"):
            defects.append(
                DefectItem(
                    code="SUSPECTED_UNIT_MISMATCH",
                    severity="HIGH",
                    category="UNITS",
                    message=(
                        f"Header $INSUNITS declares {intel.unit_evidence['insunits_name']} "
                        f"(scale {intel.unit_evidence['header_scale_to_m']}), while geometric/text dimensions "
                        f"resemble {intel.unit_evidence['heuristic_evidence_unit']}."
                    ),
                    metrics=intel.unit_evidence,
                )
            )

        if len(views) > 1:
            defects.append(
                DefectItem(
                    code="MULTI_VIEW_MODELSPACE",
                    severity="HIGH",
                    category="VIEWS",
                    message=(
                        f"Detected {len(views)} distinct drawing views/frames ({[v.view_type for v in views]}). "
                        "Target active_view_ids or region_bbox must be specified to prevent multi-view double-counting."
                    ),
                    metrics={"view_ids": [v.view_id for v in views]},
                )
            )
        for v in views:
            if v.is_nts:
                defects.append(
                    DefectItem(
                        code="CAD_NTS_VIEW_DETECTED",
                        severity="HIGH",
                        category="SCALE",
                        message=(
                            f"View '{v.view_id}' ('{v.title}') is marked NTS or Single Line / Schematic Diagram. "
                            "Geometric measurement is blocked; use it for structured schedule metadata only."
                        ),
                        metrics={"view_id": v.view_id, "view_type": v.view_type},
                    )
                )
            if v.view_type in ("ELEVATION", "SECTION"):
                defects.append(
                    DefectItem(
                        code="NON_PLAN_VIEW_DETECTED",
                        severity="MEDIUM",
                        category="VIEWS",
                        message=(
                            f"View '{v.view_id}' classified as {v.view_type} ('{v.title}'). "
                            "2D floor-height extrusion is prohibited on Elevation/Section views."
                        ),
                        metrics={"view_id": v.view_id, "view_type": v.view_type},
                    )
                )

        bad_dims = [dc for dc in intel.dimension_checks if dc.is_mismatch]
        if bad_dims:
            defects.append(
                DefectItem(
                    code="DIMENSION_SCALE_MISMATCH",
                    severity="HIGH",
                    category="SCALE",
                    message=(
                        f"Detected {len(bad_dims)} DIMENSION entities whose displayed text deviates from "
                        "actual geometric measurement (>2.5% - potential scaled detail or DIMLFAC override)."
                    ),
                    entity_ids=[d.handle for d in bad_dims[:25]],
                    metrics={"sample_ratios": [d.ratio for d in bad_dims[:10]]},
                )
            )

        unread_cnt = self._encoding_stats.get("unreadable_count", 0)
        if unread_cnt > 0:
            defects.append(
                DefectItem(
                    code="UNREADABLE_TEXT_ENCODING",
                    severity="MEDIUM",
                    category="ENCODING",
                    message=f"Found {unread_cnt} text entities with unrecoverable legacy encoding.",
                    metrics={"unreadable_count": unread_cnt},
                )
            )

        raw_types_by_layer: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        actual_post_counts: dict[str, int] = defaultdict(int)
        total_raw_entities = 0
        for e in msp:
            total_raw_entities += 1
            et_name = e.dxftype()
            actual_post_counts[et_name] += 1
            raw_types_by_layer[safe_cad_identifier(e.dxf.get("layer", "0"))][et_name] += 1

        dropped_msp = (
            compute_dropped_entities(conv.pre_entity_counts, actual_post_counts)
            if conv.pre_entity_counts
            else dict(conv.dropped_entities)
        )
        dropped_blk = dict(conv.dropped_block_entities)
        conv_warnings = list(conv.warnings)
        if dropped_msp or dropped_blk:
            loss_msg = build_entity_loss_message(
                conv.converter_used,
                conv.pre_entity_counts,
                dict(actual_post_counts),
                dropped_msp,
                dropped_blk,
            )
            if not any("dropped:" in w.lower() for w in conv_warnings):
                conv_warnings.append(loss_msg)
            loss_metrics: dict[str, Any] = {
                "converter_used": conv.converter_used,
                "pre_conversion_entities": sum(conv.pre_entity_counts.values()),
                "post_conversion_entities": total_raw_entities,
                "dropped_count": sum(dropped_msp.values()),
                "dropped_types": dropped_msp,
            }
            if dropped_blk:
                loss_metrics["dropped_block_count"] = sum(dropped_blk.values())
                loss_metrics["dropped_block_types"] = dropped_blk
            defects.insert(
                0,
                DefectItem(
                    code="DWG_CONVERSION_ENTITY_LOSS",
                    severity="HIGH",
                    category="CONVERSION",
                    message=loss_msg,
                    metrics=loss_metrics,
                ),
            )
            dropped_acis_msp = int(dropped_msp.get("3DSOLID", 0)) + int(dropped_msp.get("REGION", 0))
            dropped_acis_blk = int(dropped_blk.get("3DSOLID", 0)) + int(dropped_blk.get("REGION", 0))
            if (dropped_acis_msp + dropped_acis_blk) > 0:
                defects.append(
                    DefectItem(
                        code="UNSUPPORTED_ACIS_3DSOLID",
                        severity="HIGH",
                        category="3D_SOLID",
                        message=(
                            f"Source DWG contained {dropped_acis_msp + dropped_acis_blk} encrypted ACIS 3DSOLID/REGION entities "
                            f"({dropped_acis_msp} in Model Space, {dropped_acis_blk} in blocks) dropped during "
                            f"{conv.converter_used} conversion. Export model as IFC or explode to meshes/polylines "
                            "for exact 3D volume calculation."
                        ),
                        metrics={
                            "dropped_3dsolid_msp": int(dropped_msp.get("3DSOLID", 0)),
                            "dropped_region_msp": int(dropped_msp.get("REGION", 0)),
                            "dropped_3dsolid_blocks": int(dropped_blk.get("3DSOLID", 0)),
                            "dropped_region_blocks": int(dropped_blk.get("REGION", 0)),
                            "converter_used": conv.converter_used,
                        },
                    )
                )

        items_by_layer: dict[str, list[ExtractedGeomItem]] = defaultdict(list)
        for it in items:
            items_by_layer[it.layer].append(it)
            if it.layer not in raw_types_by_layer:
                raw_types_by_layer[it.layer][it.dxftype] += 1

        brefs_by_layer: dict[str, list[ExtractedGeomItem]] = defaultdict(list)
        for br in block_refs:
            brefs_by_layer[br.layer].append(br)

        readable_texts = [t for t in texts if t.is_readable and t.text.strip()]
        text_pts = [Point(t.x, t.y) for t in readable_texts]
        text_tree = STRtree(text_pts) if text_pts else None
        # Compute outlier-resilient 5th-95th percentile drawing span so stray distant entities never bloat search_r
        rob_span = max(extents[2] - extents[0], extents[3] - extents[1])
        cx_vals: list[float] = []
        cy_vals: list[float] = []
        for it in (items + block_refs):
            if it.geom is not None and not it.geom.is_empty:
                b = it.geom.bounds
                if all(math.isfinite(v) for v in b):
                    cx_vals.append((b[0] + b[2]) * 0.5)
                    cy_vals.append((b[1] + b[3]) * 0.5)
        if len(cx_vals) >= 20:
            cx_vals.sort()
            cy_vals.sort()
            n_c = len(cx_vals)
            p_span = max(
                cx_vals[int(n_c * 0.95)] - cx_vals[int(n_c * 0.05)],
                cy_vals[int(n_c * 0.95)] - cy_vals[int(n_c * 0.05)],
            )
            if p_span > 1e-6:
                rob_span = p_span
        search_r = max(0.5, rob_span * 0.04)

        frozen_layers: set[str] = set()
        for lyr in doc.layers:
            if lyr.is_frozen() or lyr.is_off():
                frozen_layers.add(safe_cad_identifier(lyr.dxf.name))

        all_layer_names = sorted(set(raw_types_by_layer.keys()) | set(items_by_layer.keys()) | set(brefs_by_layer.keys()))
        est_scale = intel.unit_evidence.get("header_scale_to_m") or intel.unit_evidence.get("heuristic_evidence_scale_to_m") or 1.0
        collinear_tol_raw = max(1e-4, 0.001 / max(est_scale, 1e-6))

        profiles: list[LayerOrClassProfile] = []
        for lname in all_layer_names:
            l_items = items_by_layer.get(lname, [])
            l_brefs = brefs_by_layer.get(lname, [])
            et_counts = dict(raw_types_by_layer.get(lname, {}))
            for it in l_items:
                if it.dxftype not in et_counts:
                    et_counts[it.dxftype] = 0

            ecount = max(sum(et_counts.values()), len(l_items) + len(l_brefs))
            if ecount == 0:
                continue

            is_xref = "|" in lname or any(lname.startswith(f"{x['block_name']}|") for x in xrefs)
            closed_polys = [it for it in l_items if it.geom_kind == "closed_poly"]
            open_polys = [it for it in l_items if it.geom_kind == "open_poly"]
            hatches = [it for it in l_items if it.geom_kind == "hatch"]
            lines_and_curves = [it for it in l_items if it.geom_kind in ("curve_or_line", "open_poly")]
            acis_solids = [it for it in l_items if it.geom_kind == "acis_solid"]

            blk_map: dict[str, int] = defaultdict(int)
            blk_attr_samples: dict[str, list[dict[str, str]]] = defaultdict(list)
            non_uniform_handles: list[str] = []
            for br in l_brefs:
                eff_bname = br.effective_block_name or br.block_name
                blk_map[eff_bname] += 1
                if br.attributes and len(blk_attr_samples[eff_bname]) < 25:
                    blk_attr_samples[eff_bname].append({"handle": br.handle, **dict(br.attributes)})
                sx, sy, _ = br.block_scale
                if abs(abs(sx) - abs(sy)) > 1e-3 or sx < 0 or sy < 0:
                    non_uniform_handles.append(br.handle)

            if non_uniform_handles:
                defects.append(
                    DefectItem(
                        code="NON_UNIFORM_OR_MIRRORED_BLOCKS",
                        severity="INFO",
                        category="BLOCKS",
                        message=(
                            f"Layer '{lname}' has {len(non_uniform_handles)} non-uniformly scaled or mirrored block inserts "
                            "(expanded accurately via affine transformation matrix)."
                        ),
                        layer_or_class=lname,
                        entity_ids=non_uniform_handles[:25],
                    )
                )

            if acis_solids:
                defects.append(
                    DefectItem(
                        code="UNSUPPORTED_ACIS_3DSOLID",
                        severity="HIGH",
                        category="3D_SOLID",
                        message=(
                            f"Layer '{lname}' contains {len(acis_solids)} encrypted ACIS 3DSOLID/REGION entities. "
                            "Export model as IFC or explode to meshes/polylines for exact 3D volume calculation."
                        ),
                        layer_or_class=lname,
                        entity_ids=[a.root_handle for a in acis_solids[:25]],
                    )
                )

            micro_gap_items = [
                op for op in open_polys
                if 1e-6 < op.open_gap_raw <= max(0.5 / max(est_scale, 1e-6), op.raw_length * 0.20)
            ]
            if micro_gap_items:
                defects.append(
                    DefectItem(
                        code="OPEN_POLYLINE_GAP",
                        severity="HIGH",
                        category="GEOMETRY_CLOSURE",
                        message=(
                            f"Layer '{lname}' has {len(micro_gap_items)} unclosed polylines with gaps "
                            f"(min gap={min(x.open_gap_raw for x in micro_gap_items):.4f}, "
                            f"max gap={max(x.open_gap_raw for x in micro_gap_items):.4f} drawing units)."
                        ),
                        layer_or_class=lname,
                        entity_ids=[x.root_handle for x in micro_gap_items[:30]],
                        metrics={
                            "count": len(micro_gap_items),
                            "gaps_raw": [round(x.open_gap_raw, 5) for x in micro_gap_items[:15]],
                        },
                    )
                )

            pair_ratio = 0.0
            wall_thks: list[float] = []
            if 0 < len(lines_and_curves) <= 8000:
                ov = analyze_and_deduplicate_lines(lines_and_curves, collinear_tol=collinear_tol_raw)
                if ov.overlap_excess_length > collinear_tol_raw * 5 and ov.overlapping_handles:
                    defects.append(
                        DefectItem(
                            code="OVERLAPPING_COLLINEAR_SEGMENTS",
                            severity="HIGH",
                            category="DUPLICATE_GEOMETRY",
                            message=(
                                f"Layer '{lname}' contains overlapping collinear segments inflating raw length by "
                                f"{ov.overlap_excess_length:.4f} drawing units ({len(ov.overlapping_handles)} entities)."
                            ),
                            layer_or_class=lname,
                            entity_ids=ov.overlapping_handles[:30],
                            metrics={
                                "raw_length": round(ov.raw_total_length, 4),
                                "deduplicated_length": round(ov.deduplicated_length, 4),
                                "excess_length": round(ov.overlap_excess_length, 4),
                            },
                        )
                    )
                if len(ov.merged_segments) <= 3000:
                    pw = compute_paired_wall_centerlines(
                        ov.merged_segments,
                        min_thickness_raw=0.07 / max(est_scale, 1e-6),
                        max_thickness_raw=0.85 / max(est_scale, 1e-6),
                    )
                    pair_ratio = pw.pair_ratio
                    wall_thks = pw.detected_thicknesses

            if hatches and closed_polys:
                dups = detect_hatch_boundary_duplicates(hatches, closed_polys)
                if dups:
                    defects.append(
                        DefectItem(
                            code="HATCH_BOUNDARY_DUPLICATE",
                            severity="MEDIUM",
                            category="DUPLICATE_GEOMETRY",
                            message=f"Layer '{lname}' has {len(dups)} HATCH entities duplicating closed boundary polygons (IoU >= 0.90).",
                            layer_or_class=lname,
                            entity_ids=[d[0] for d in dups[:20]] + [d[1] for d in dups[:20]],
                            metrics={"duplicate_pair_count": len(dups)},
                        )
                    )

            nearby_samples: list[str] = []
            if text_tree is not None and (l_items or l_brefs):
                sample_geoms = [it.geom for it in (l_items[:15] + l_brefs[:10]) if it.geom is not None]
                seen_txt: set[str] = set()
                for sg in sample_geoms:
                    idxs = text_tree.query(sg.buffer(search_r))
                    for ti in idxs:
                        txt_val = readable_texts[int(ti)].text.replace("\n", " ").strip()
                        if txt_val and txt_val not in seen_txt:
                            seen_txt.add(txt_val)
                            nearby_samples.append(txt_val[:60])
                        if len(nearby_samples) >= 8:
                            break
                    if len(nearby_samples) >= 8:
                        break

            lengths_raw = [it.raw_length for it in lines_and_curves if it.raw_length > 0]
            areas_raw = [it.raw_area for it in (closed_polys + hatches) if it.raw_area > 0]
            role_hint = classify_layer_role_hint(lname, is_xref, et_counts, len(l_items) + len(l_brefs))

            profiles.append(
                LayerOrClassProfile(
                    name=lname,
                    source_kind="DXF_LAYER",
                    entity_count=ecount,
                    entity_types=et_counts,
                    suggested_role=role_hint,
                    is_xref=is_xref,
                    is_frozen_or_off=lname in frozen_layers,
                    closed_polyline_count=len(closed_polys),
                    open_polyline_count=len(open_polys),
                    hatch_count=len(hatches),
                    block_names=dict(blk_map),
                    parallel_pair_ratio=pair_ratio,
                    estimated_wall_thicknesses_raw=wall_thks,
                    length_stats_raw=_stats_summary(lengths_raw),
                    area_stats_raw=_stats_summary(areas_raw),
                    sample_nearby_texts=nearby_samples,
                    block_attribute_samples=dict(blk_attr_samples),
                )
            )

        conv_info: dict[str, Any] = {
            "converter_used": conv.converter_used,
            "dxf_version": str(doc.dxfversion),
            "elapsed_sec": conv.elapsed_sec,
            "warnings": conv_warnings,
        }
        if conv.pre_entity_counts or dropped_msp or dropped_blk:
            conv_info["pre_conversion_entities"] = sum(conv.pre_entity_counts.values())
            conv_info["post_conversion_entities"] = total_raw_entities
            conv_info["pre_entity_types"] = dict(sorted(conv.pre_entity_counts.items()))
            conv_info["post_entity_types"] = dict(sorted(actual_post_counts.items()))
            conv_info["dropped_entity_types"] = dropped_msp
            if dropped_blk:
                conv_info["dropped_block_entity_types"] = dropped_blk

        return CanonicalInspection(
            inspection_id=f"INSP-{uuid.uuid4().hex[:12].upper()}",
            engine_version=__version__,
            source_format="DWG" if self.source_path.suffix.lower() == ".dwg" else "DXF",
            source_files=[str(self.source_path)],
            source_sha256=sha,
            conversion_info=conv_info,
            header_units=intel.unit_evidence,
            extents_bbox=extents,
            total_entities=total_raw_entities,
            views=views,
            xrefs=xrefs,
            layers_or_classes=profiles,
            defects=defects,
            intelligence=intel,
            encoding_stats=self._encoding_stats,
        )
