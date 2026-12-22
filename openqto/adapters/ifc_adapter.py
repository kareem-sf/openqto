"""Unified IFC (IFC2x3, IFC4, IFC4.3 & Federated Models) Adapter with 3D BRep Mesh QTO & Qto_* Cross-Audit."""

from __future__ import annotations

import math
import os
import pickle
import tempfile
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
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
    SpotLevelItem,
    ViewCluster,
)
from ._ifc_step_fallback import parse_ifc_step_file
from .base import BaseQTOAdapter, compute_sha256

_FORCE_PURE_IFC = os.environ.get("OPENQTO_FORCE_PURE_IFC", "").strip().lower() in ("1", "true", "yes")
HAS_IFCOPENSHELL = False
if not _FORCE_PURE_IFC:
    try:
        import ifcopenshell  # type: ignore[import-not-found]
        import ifcopenshell.geom  # type: ignore[import-not-found]
        import ifcopenshell.util.element as ifc_elem  # type: ignore[import-not-found]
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

_MEM_IFC_CACHE: dict[str, tuple[list[ExtractedIFCElement], list[str], dict[str, float | None]]] = {}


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


def _compute_mesh_quantities(verts_flat: Sequence[float], faces_flat: Sequence[int], ifc_class: str) -> dict[str, Any]:
    """Computes exact 3D BRep triangulated mesh net volume, semantic net face area, OBB length/thickness/height."""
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

    signed_vols = np.einsum("ij,ij->i", v0, cross) / 6.0
    net_volume = abs(float(signed_vols.sum()))

    valid_mask = tri_norms > 1e-12
    normals = np.zeros_like(cross)
    normals[valid_mask] = cross[valid_mask] / tri_norms[valid_mask, None]

    xy = v[:, :2]
    xy_centered = xy - xy.mean(axis=0)
    eigvecs = np.eye(2)
    p_min = np.array([min_pt[0], min_pt[1]])
    p_max = np.array([max_pt[0], max_pt[1]])
    if len(xy) >= 3:
        cov = np.cov(xy_centered, rowvar=False)
        eigvals, eigvecs = np.linalg.eigh(cov)
        order = np.argsort(eigvals)[::-1]
        eigvecs = eigvecs[:, order]
        proj = xy_centered @ eigvecs
        p_min = proj.min(axis=0)
        p_max = proj.max(axis=0)
        span_major = float(p_max[0] - p_min[0])
        span_minor = float(p_max[1] - p_min[1])
    else:
        span_major = float(max_pt[0] - min_pt[0])
        span_minor = float(max_pt[1] - min_pt[1])

    cls_low = ifc_class.lower()

    if any(k in cls_low for k in ("slab", "roof", "covering", "footing", "plate", "ramp", "landing")):
        up_mask = normals[:, 2] > 0.45
        down_mask = normals[:, 2] < -0.45
        up_area = float(tri_areas[up_mask].sum())
        down_area = float(tri_areas[down_mask].sum())
        net_area = max(up_area, down_area) if max(up_area, down_area) > 1e-6 else total_surface * 0.5
        length_m = span_major
        thickness_m = dz
        height_m = dz
    elif any(k in cls_low for k in ("wall", "curtainwall", "window", "door")):
        horiz_mag = np.hypot(normals[:, 0], normals[:, 1])
        vert_face_mask = (np.abs(normals[:, 2]) < 0.5) & (horiz_mag > 0.7)
        if np.any(vert_face_mask):
            h_normals = normals[vert_face_mask, :2] / horiz_mag[vert_face_mask, None]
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
    elif any(k in cls_low for k in ("pipe", "duct", "cable", "beam", "member", "railing", "pile")):
        xyz_centered = v - v.mean(axis=0)
        if len(v) >= 3:
            cov3 = np.cov(xyz_centered, rowvar=False)
            ev3, evec3 = np.linalg.eigh(cov3)
            p3 = xyz_centered @ evec3[:, np.argsort(ev3)[::-1]]
            spans3 = p3.max(axis=0) - p3.min(axis=0)
            length_m = float(spans3[0])
            thickness_m = float(spans3[1])
            height_m = float(spans3[2])
        else:
            length_m = max(span_major, dz)
            thickness_m = span_minor
            height_m = dz
        net_area = total_surface
    else:
        length_m = span_major
        thickness_m = span_minor
        height_m = dz
        net_area = total_surface

    b_pts = [
        (float(min_pt[0]), float(min_pt[1])),
        (float(max_pt[0]), float(min_pt[1])),
        (float(max_pt[0]), float(max_pt[1])),
        (float(min_pt[0]), float(max_pt[1])),
    ]
    if len(xy) >= 4 and span_major > 1e-3:
        c_mean = xy.mean(axis=0)
        corners_local = np.array([
            [p_min[0], p_min[1]],
            [p_max[0], p_min[1]],
            [p_max[0], p_max[1]],
            [p_min[0], p_max[1]],
        ])
        corners_world = corners_local @ eigvecs.T + c_mean
        b_pts = [(round(float(pt[0]), 3), round(float(pt[1]), 3)) for pt in corners_world]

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


def _extract_qto_psets(element: Any) -> tuple[bool, dict[str, float]]:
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
            if "volume" in klow or "area" in klow or any(w in klow for w in ("length", "width", "height", "depth", "perimeter")):
                qto_vals[k] = fval

    return has_qto, qto_vals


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
    return "Unassigned_Spatial_Container", None


class IFCAdapter(BaseQTOAdapter):
    """Deterministic IFC2x3 / IFC4 / IFC4.3 & Federated BIM Adapter."""

    def __init__(self, source_paths: Sequence[Path]) -> None:
        self.source_paths = [Path(p).resolve() for p in source_paths]
        self._sha256: str | None = None
        self._elements: list[ExtractedIFCElement] = []
        self._schemas: list[str] = []
        self._storeys: dict[str, float | None] = {}

    @property
    def sha256(self) -> str:
        if self._sha256 is None:
            self._sha256 = compute_sha256(self.source_paths)
        return self._sha256

    def extract_elements(self) -> list[ExtractedIFCElement]:
        if self._elements:
            return self._elements

        mode_tag = "full" if HAS_IFCOPENSHELL else "step"
        key = f"{mode_tag}:{self.sha256}"
        if key in _MEM_IFC_CACHE:
            self._elements, self._schemas, self._storeys = _MEM_IFC_CACHE[key]
            return self._elements

        pkl_path = Path(tempfile.gettempdir()) / "qto_geom_cache" / f"ifc_{mode_tag}_{self.sha256[:24]}.pkl"
        if pkl_path.exists():
            try:
                cached = pickle.loads(pkl_path.read_bytes())
                self._elements, self._schemas, self._storeys = cached
                _MEM_IFC_CACHE[key] = cached
                return self._elements
            except Exception:
                pass

        elements_out: list[ExtractedIFCElement] = []

        if not HAS_IFCOPENSHELL:
            for spath in self.source_paths:
                schema, storeys_map, raw_els = parse_ifc_step_file(spath)
                self._schemas.append(schema)
                self._storeys.update(storeys_map)
                for rd in raw_els:
                    elements_out.append(ExtractedIFCElement(**rd))
            self._elements = elements_out
            payload = (elements_out, self._schemas, self._storeys)
            _MEM_IFC_CACHE[key] = payload
            try:
                pkl_path.parent.mkdir(parents=True, exist_ok=True)
                pkl_path.write_bytes(pickle.dumps(payload, protocol=pickle.HIGHEST_PROTOCOL))
            except Exception:
                pass
            return elements_out

        num_threads = max(1, min(8, os.cpu_count() or 2))

        for spath in self.source_paths:
            model = ifcopenshell.open(str(spath))
            self._schemas.append(str(model.schema))
            try:
                l_scale = float(ifc_unit.calculate_unit_scale(model, "LENGTHUNIT"))
            except Exception:
                l_scale = 1.0

            for st_cls in ("IfcBuildingStorey", "IfcSpatialStructureElement"):
                try:
                    for st in model.by_type(st_cls):
                        if st.is_a() in ("IfcProject", "IfcSite", "IfcBuilding", "IfcSpace"):
                            continue
                        sname = str(getattr(st, "Name", "") or getattr(st, "LongName", "") or st.is_a())
                        elev = getattr(st, "Elevation", None)
                        elev_m = round(float(elev) * l_scale, 4) if isinstance(elev, (int, float)) else None
                        self._storeys[sname] = elev_m
                except Exception:
                    continue

            geom_map: dict[int, dict[str, Any]] = {}
            settings = ifcopenshell.geom.settings()
            settings.set(settings.USE_WORLD_COORDS, True)
            try:
                iterator = ifcopenshell.geom.iterator(settings, model, num_threads)
                if iterator.initialize():
                    while True:
                        shape = iterator.get()
                        ent = model.by_id(shape.id)
                        if ent.is_a() not in SKIP_IFC_CLASSES and not any(ent.is_a(sc) for sc in SKIP_IFC_CLASSES):
                            geom_map[shape.id] = _compute_mesh_quantities(
                                shape.geometry.verts, shape.geometry.faces, ent.is_a()
                            )
                        if not iterator.next():
                            break
            except Exception:
                pass

            products = model.by_type("IfcElement")
            if not products:
                products = [p for p in model.by_type("IfcProduct") if not any(p.is_a(sc) for sc in SKIP_IFC_CLASSES)]

            for prod in products:
                if any(prod.is_a(sc) for sc in SKIP_IFC_CLASSES):
                    continue
                gid = str(getattr(prod, "GlobalId", "") or f"ID_{prod.id()}")
                ifc_cls = prod.is_a()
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
                has_qto, qto_vals = _extract_qto_psets(prod)
                gdata = geom_map.get(prod.id())

                elements_out.append(
                    ExtractedIFCElement(
                        global_id=gid,
                        ifc_class=ifc_cls,
                        type_name=tname,
                        class_type_key=class_key,
                        name=str(getattr(prod, "Name", "") or tname),
                        storey=storey_name,
                        storey_elevation_m=storey_elev,
                        source_file=spath.name,
                        net_volume_m3=gdata["volume"] if gdata else 0.0,
                        net_area_m2=gdata["net_area"] if gdata else 0.0,
                        total_surface_area_m2=gdata["surface_area"] if gdata else 0.0,
                        length_m=gdata["length"] if gdata else 0.0,
                        width_or_thk_m=gdata["thickness"] if gdata else 0.0,
                        height_m=gdata["height"] if gdata else 0.0,
                        bbox_3d_m=gdata["bbox"] if gdata else [0.0] * 6,
                        verts_2d=gdata["footprint_pts"] if gdata else [],
                        qto_pset_values=qto_vals,
                        has_qto_pset=has_qto,
                        has_geometry=gdata is not None and (gdata["volume"] > 0 or gdata["surface_area"] > 0),
                    )
                )

        self._elements = elements_out
        payload = (elements_out, self._schemas, self._storeys)
        _MEM_IFC_CACHE[key] = payload
        try:
            pkl_path.parent.mkdir(parents=True, exist_ok=True)
            pkl_path.write_bytes(pickle.dumps(payload, protocol=pickle.HIGHEST_PROTOCOL))
        except Exception:
            pass
        return elements_out

    def _detect_3d_element_clashes(self, elements: list[ExtractedIFCElement]) -> list[tuple[str, str, float]]:
        candidates = [
            el for el in elements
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

        valid_geoms = [e for e in elements if e.has_geometry]
        if valid_geoms:
            extents = [
                round(min(e.bbox_3d_m[0] for e in valid_geoms), 4),
                round(min(e.bbox_3d_m[1] for e in valid_geoms), 4),
                round(max(e.bbox_3d_m[3] for e in valid_geoms), 4),
                round(max(e.bbox_3d_m[4] for e in valid_geoms), 4),
            ]
        else:
            extents = [0.0, 0.0, 0.0, 0.0]

        gid_counts: dict[str, list[str]] = defaultdict(list)
        for el in elements:
            gid_counts[el.global_id].append(el.source_file)
        dup_gids = {g: files for g, files in gid_counts.items() if len(files) > 1}
        if dup_gids:
            defects.append(
                DefectItem(
                    code="DUPLICATE_IFC_GLOBAL_ID",
                    severity="HIGH",
                    category="FEDERATION_DUPLICATE",
                    message=f"Detected {len(dup_gids)} duplicate IFC GlobalIds across elements/files.",
                    entity_ids=list(dup_gids.keys())[:30],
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
            if q_vol and el.net_volume_m3 > 1e-4:
                rel_diff = abs(el.net_volume_m3 - q_vol) / el.net_volume_m3
                if 0.01 < rel_diff < 100.0:
                    mismatch_ids.append(el.global_id)
                    if len(mismatch_samples) < 10:
                        mismatch_samples.append({
                            "global_id": el.global_id,
                            "class": el.ifc_class,
                            "geom_net_volume_m3": round(el.net_volume_m3, 4),
                            "qto_net_volume": round(q_vol, 4),
                            "delta_pct": round(rel_diff * 100.0, 2),
                        })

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
                    "and were read in lightweight mode (counts and available dimensions extracted). "
                    "To get full 3D areas/volumes in offline chat, re-export from Revit with 'Export base quantities' "
                    "enabled (IFC Export Setup -> Property Sets), or install openqto[bim] locally."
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
                        f"Detected {len(mismatch_ids)} IFC elements where exported Qto_NetVolume deviates by >1% "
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

        intel = DrawingIntelligence(
            spot_levels=spot_levels,
            inferred_level_deltas=deltas,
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
