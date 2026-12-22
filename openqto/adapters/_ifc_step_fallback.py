"""Pure-Python ISO 10303-21 (STEP) IFC fallback parser for offline sandboxes without ifcopenshell."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

_ENTITY_LINE_RE = re.compile(r"^#(\d+)\s*=\s*([A-Z0-9_]+)\s*\((.*)\)\s*$", re.DOTALL)
_SCHEMA_RE = re.compile(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']+)'", re.IGNORECASE)
_X2_RE = re.compile(r"\\X2\\([0-9A-Fa-f]+)\\X0\\")
_REF_RE = re.compile(r"#(\d+)")

# Standard IFC building/MEP/civil element classes (uppercase STEP names)
_IFC_ELEMENT_CLASSES: dict[str, str] = {
    "IFCWALL": "IfcWall",
    "IFCWALLSTANDARDCASE": "IfcWallStandardCase",
    "IFCWALLELEMENTEDCASE": "IfcWallElementedCase",
    "IFCSLAB": "IfcSlab",
    "IFCSLABSTANDARDCASE": "IfcSlabStandardCase",
    "IFCSLABELEMENTEDCASE": "IfcSlabElementedCase",
    "IFCCOLUMN": "IfcColumn",
    "IFCCOLUMNSTANDARDCASE": "IfcColumnStandardCase",
    "IFCBEAM": "IfcBeam",
    "IFCBEAMSTANDARDCASE": "IfcBeamStandardCase",
    "IFCDOOR": "IfcDoor",
    "IFCDOORSTANDARDCASE": "IfcDoorStandardCase",
    "IFCWINDOW": "IfcWindow",
    "IFCWINDOWSTANDARDCASE": "IfcWindowStandardCase",
    "IFCROOF": "IfcRoof",
    "IFCSTAIR": "IfcStair",
    "IFCSTAIRFLIGHT": "IfcStairFlight",
    "IFCRAMP": "IfcRamp",
    "IFCRAMPFLIGHT": "IfcRampFlight",
    "IFCCOVERING": "IfcCovering",
    "IFCFOOTING": "IfcFooting",
    "IFCPILE": "IfcPile",
    "IFCPLATE": "IfcPlate",
    "IFCPLATESTANDARDCASE": "IfcPlateStandardCase",
    "IFCMEMBER": "IfcMember",
    "IFCMEMBERSTANDARDCASE": "IfcMemberStandardCase",
    "IFCCURTAINWALL": "IfcCurtainWall",
    "IFCRAILING": "IfcRailing",
    "IFCCHIMNEY": "IfcChimney",
    "IFCSHADINGDEVICE": "IfcShadingDevice",
    "IFCBUILDINGELEMENTPROXY": "IfcBuildingElementProxy",
    "IFCFURNISHINGELEMENT": "IfcFurnishingElement",
    "IFCFURNITURE": "IfcFurniture",
    "IFCPIPESEGMENT": "IfcPipeSegment",
    "IFCPIPEFITTING": "IfcPipeFitting",
    "IFCDUCTSEGMENT": "IfcDuctSegment",
    "IFCDUCTFITTING": "IfcDuctFitting",
    "IFCCABLECARRIERSEGMENT": "IfcCableCarrierSegment",
    "IFCCABLECARRIERFITTING": "IfcCableCarrierFitting",
    "IFCCABLESEGMENT": "IfcCableSegment",
    "IFCFLOWTERMINAL": "IfcFlowTerminal",
    "IFCFLOWSEGMENT": "IfcFlowSegment",
    "IFCFLOWFITTING": "IfcFlowFitting",
    "IFCFLOWCONTROLLER": "IfcFlowController",
    "IFCFLOWMOVINGDEVICE": "IfcFlowMovingDevice",
    "IFCFLOWSTORAGEDEVICE": "IfcFlowStorageDevice",
    "IFCFLOWTREATMENTDEVICE": "IfcFlowTreatmentDevice",
    "IFCENERGYCONVERSIONDEVICE": "IfcEnergyConversionDevice",
    "IFCDISTRIBUTIONCONTROLELEMENT": "IfcDistributionControlElement",
    "IFCDISTRIBUTIONFLOWELEMENT": "IfcDistributionFlowElement",
    "IFCDISTRIBUTIONELEMENT": "IfcDistributionElement",
    "IFCSANITARYTERMINAL": "IfcSanitaryTerminal",
    "IFCAIRTERMINAL": "IfcAirTerminal",
    "IFCFIRESUPPRESSIONTERMINAL": "IfcFireSuppressionTerminal",
    "IFCLIGHTFIXTURE": "IfcLightFixture",
    "IFCOUTLET": "IfcOutlet",
    "IFCSWITCHINGDEVICE": "IfcSwitchingDevice",
    "IFCVALVE": "IfcValve",
    "IFCPUMP": "IfcPump",
    "IFCFAN": "IfcFan",
    "IFCTANK": "IfcTank",
    "IFCBOILER": "IfcBoiler",
    "IFCCHILLER": "IfcChiller",
    "IFCREINFORCINGBAR": "IfcReinforcingBar",
    "IFCREINFORCINGMESH": "IfcReinforcingMesh",
    "IFCTENDON": "IfcTendon",
    "IFCMECHANICALFASTENER": "IfcMechanicalFastener",
    "IFCFASTENER": "IfcFastener",
}

_PREFIX_SCALE: dict[str, float] = {
    "MILLI": 1e-3,
    "CENTI": 1e-2,
    "DECI": 1e-1,
    "KILO": 1e3,
    "MICRO": 1e-6,
}


def _decode_step_str(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        s = s[1:-1].replace("''", "'")

    def _x2(m: re.Match[str]) -> str:
        hex_s = m.group(1)
        try:
            return bytes.fromhex(hex_s).decode("utf-16-be")
        except Exception:
            return m.group(0)

    return _X2_RE.sub(_x2, s)


def _split_top_level(args_str: str) -> list[str]:
    """Splits a STEP entity argument string on top-level commas respecting quotes and parentheses."""
    out: list[str] = []
    buf: list[str] = []
    depth = 0
    in_str = False
    i = 0
    n = len(args_str)
    while i < n:
        ch = args_str[i]
        if ch == "'":
            buf.append(ch)
            if in_str and i + 1 < n and args_str[i + 1] == "'":
                buf.append("'")
                i += 2
                continue
            in_str = not in_str
        elif not in_str:
            if ch == "(":
                depth += 1
                buf.append(ch)
            elif ch == ")":
                depth = max(0, depth - 1)
                buf.append(ch)
            elif ch == "," and depth == 0:
                out.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail or out:
        out.append(tail)
    return out


def _parse_float(token: str) -> float | None:
    t = token.strip()
    if not t or t in ("$", "*"):
        return None
    # Unwrap typed STEP values like IFCLENGTHMEASURE(3.2)
    m = re.match(r"^[A-Z0-9_]+\(([^()]+)\)$", t)
    if m:
        t = m.group(1).strip()
    try:
        v = float(t)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def _parse_refs(token: str) -> list[int]:
    return [int(m) for m in _REF_RE.findall(token)]


def _iter_step_statements(raw_text: str) -> tuple[str, dict[int, tuple[str, str]]]:
    schema_m = _SCHEMA_RE.search(raw_text[:8192])
    schema = schema_m.group(1) if schema_m else "IFC4"

    data_idx = raw_text.upper().find("DATA;")
    body = raw_text[data_idx + 5 :] if data_idx != -1 else raw_text
    end_idx = body.upper().find("ENDSEC;")
    if end_idx != -1:
        body = body[:end_idx]

    entities: dict[int, tuple[str, str]] = {}
    buf: list[str] = []
    in_str = False
    for ch in body:
        if ch == "'":
            in_str = not in_str
            buf.append(ch)
        elif ch == ";" and not in_str:
            stmt = "".join(buf).strip()
            buf = []
            if stmt.startswith("#"):
                m = _ENTITY_LINE_RE.match(stmt)
                if m:
                    entities[int(m.group(1))] = (m.group(2).upper(), m.group(3))
        elif ch in ("\r", "\n") and not in_str:
            continue
        else:
            buf.append(ch)

    return schema, entities


def _detect_length_scale(entities: dict[int, tuple[str, str]]) -> float:
    for _, (etype, args_raw) in entities.items():
        if etype == "IFCSIUNIT":
            parts = _split_top_level(args_raw)
            if len(parts) >= 4 and "LENGTHUNIT" in parts[1].upper() and "METRE" in parts[3].upper():
                pref = parts[2].strip(".").upper()
                return _PREFIX_SCALE.get(pref, 1.0)
    for _, (etype, args_raw) in entities.items():
        if etype == "IFCCONVERSIONBASEDUNIT":
            up = args_raw.upper()
            if "LENGTHUNIT" in up:
                if "FOOT" in up or "FEET" in up:
                    return 0.3048
                if "INCH" in up:
                    return 0.0254
    return 1.0


def parse_ifc_step_file(spath: Path) -> tuple[str, dict[str, float | None], list[dict[str, Any]]]:
    """Parses an IFC file in pure Python, returning (schema, storeys_dict, raw_element_dicts)."""
    raw_text = spath.read_text(encoding="utf-8", errors="replace")
    schema, entities = _iter_step_statements(raw_text)
    l_scale = _detect_length_scale(entities)

    # 1. Storeys
    storey_by_id: dict[int, tuple[str, float | None]] = {}
    storeys_out: dict[str, float | None] = {}
    for eid, (etype, args_raw) in entities.items():
        if etype == "IFCBUILDINGSTOREY":
            parts = _split_top_level(args_raw)
            name = _decode_step_str(parts[2]) if len(parts) > 2 and parts[2] != "$" else ""
            long_name = _decode_step_str(parts[7]) if len(parts) > 7 and parts[7] != "$" else ""
            sname = (name or long_name or f"Storey_{eid}").strip()
            elev_raw = _parse_float(parts[9]) if len(parts) > 9 else None
            elev_m = round(elev_raw * l_scale, 4) if elev_raw is not None else None
            storey_by_id[eid] = (sname, elev_m)
            storeys_out[sname] = elev_m

    # 2. Spatial containment (element -> storey)
    elem_to_storey: dict[int, tuple[str, float | None]] = {}
    for _, (etype, args_raw) in entities.items():
        if etype == "IFCRELCONTAINEDINSPATIALSTRUCTURE":
            parts = _split_top_level(args_raw)
            if len(parts) >= 6:
                rel_elems = _parse_refs(parts[4])
                struct_refs = _parse_refs(parts[5])
                if struct_refs and struct_refs[0] in storey_by_id:
                    sinfo = storey_by_id[struct_refs[0]]
                    for reid in rel_elems:
                        elem_to_storey[reid] = sinfo

    # 3. Type names (element -> type name)
    type_names: dict[int, str] = {}
    for eid, (etype, args_raw) in entities.items():
        if etype.endswith("TYPE") and etype.startswith("IFC"):
            parts = _split_top_level(args_raw)
            if len(parts) > 2 and parts[2] != "$":
                t = _decode_step_str(parts[2]).strip()
                if t:
                    type_names[eid] = t

    elem_to_type: dict[int, str] = {}
    for _, (etype, args_raw) in entities.items():
        if etype == "IFCRELDEFINESBYTYPE":
            parts = _split_top_level(args_raw)
            if len(parts) >= 6:
                rel_objs = _parse_refs(parts[4])
                trefs = _parse_refs(parts[5])
                if trefs and trefs[0] in type_names:
                    tn = type_names[trefs[0]]
                    for oid in rel_objs:
                        elem_to_type[oid] = tn

    # 4. Quantities (IFCELEMENTQUANTITY & numeric IFCPROPERTYSET)
    qty_single: dict[int, tuple[str, float, str]] = {}
    for eid, (etype, args_raw) in entities.items():
        if etype in (
            "IFCQUANTITYLENGTH",
            "IFCQUANTITYAREA",
            "IFCQUANTITYVOLUME",
            "IFCQUANTITYCOUNT",
            "IFCQUANTITYWEIGHT",
        ):
            parts = _split_top_level(args_raw)
            if len(parts) >= 4:
                qname = _decode_step_str(parts[0]).strip()
                qval = _parse_float(parts[3])
                if qname and qval is not None and qval > 0:
                    # Quantities in IFC STEP are normally in project units unless already SI
                    if etype == "IFCQUANTITYLENGTH":
                        # Convert if project is in mm/cm and value looks like raw length
                        pass
                    qty_single[eid] = (qname, qval, etype)
        elif etype == "IFCPROPERTYSINGLEVALUE":
            parts = _split_top_level(args_raw)
            if len(parts) >= 3:
                pname = _decode_step_str(parts[0]).strip()
                pval = _parse_float(parts[2])
                if pname and pval is not None and pval > 0:
                    qty_single[eid] = (pname, pval, etype)

    qset_map: dict[int, tuple[bool, dict[str, float]]] = {}
    for eid, (etype, args_raw) in entities.items():
        if etype == "IFCELEMENTQUANTITY":
            parts = _split_top_level(args_raw)
            if len(parts) >= 6:
                qrefs = _parse_refs(parts[5])
                vals: dict[str, float] = {}
                for qr in qrefs:
                    if qr in qty_single:
                        qn, qv, _ = qty_single[qr]
                        vals[qn] = qv
                if vals:
                    qset_map[eid] = (True, vals)
        elif etype == "IFCPROPERTYSET":
            parts = _split_top_level(args_raw)
            if len(parts) >= 5:
                pset_name = _decode_step_str(parts[2]).lower() if parts[2] != "$" else ""
                if any(k in pset_name for k in ("qto_", "basequantities", "quantities", "dimensions")):
                    prefs = _parse_refs(parts[4])
                    vals = {}
                    for pr in prefs:
                        if pr in qty_single:
                            pn, pv, _ = qty_single[pr]
                            pl = pn.lower()
                            if any(w in pl for w in ("volume", "area", "length", "width", "height", "depth", "thickness", "perimeter")):
                                vals[pn] = pv
                    if vals:
                        is_qto = "qto_" in pset_name or "basequantities" in pset_name
                        qset_map[eid] = (is_qto, vals)

    elem_qtos: dict[int, dict[str, float]] = {}
    elem_has_qto: dict[int, bool] = {}
    for _, (etype, args_raw) in entities.items():
        if etype == "IFCRELDEFINESBYPROPERTIES":
            parts = _split_top_level(args_raw)
            if len(parts) >= 6:
                rel_objs = _parse_refs(parts[4])
                prefs = _parse_refs(parts[5])
                for pr in prefs:
                    if pr in qset_map:
                        is_qto, qvals = qset_map[pr]
                        for oid in rel_objs:
                            elem_qtos.setdefault(oid, {}).update(qvals)
                            if is_qto:
                                elem_has_qto[oid] = True

    # 5. Extract building/MEP/civil elements
    raw_elements: list[dict[str, Any]] = []
    for eid, (etype, args_raw) in entities.items():
        canonical_cls = _IFC_ELEMENT_CLASSES.get(etype)
        if canonical_cls is None:
            continue
        parts = _split_top_level(args_raw)
        gid = _decode_step_str(parts[0]).strip() if len(parts) > 0 and parts[0] != "$" else f"ID_{eid}"
        raw_name = _decode_step_str(parts[2]).strip() if len(parts) > 2 and parts[2] != "$" else ""
        obj_type = _decode_step_str(parts[4]).strip() if len(parts) > 4 and parts[4] != "$" else ""

        tname = (elem_to_type.get(eid) or obj_type or raw_name or "Default").strip()
        if ":" in tname and tname.rsplit(":", 1)[-1].isdigit():
            tname = tname.rsplit(":", 1)[0].strip()

        storey_name, storey_elev = elem_to_storey.get(eid, ("Unassigned_Spatial_Container", None))
        qvals = dict(elem_qtos.get(eid, {}))
        has_qto = bool(elem_has_qto.get(eid, False))

        # Normalize key quantities from Qto_* / BaseQuantities
        def _pick(keys: tuple[str, ...], scale_pow: int = 0) -> float:
            qlow = {k.lower(): v for k, v in qvals.items()}
            for k in keys:
                if k in qlow and qlow[k] > 0:
                    val = qlow[k]
                    # IFC Qto_* values exported by Revit/ArchiCAD are normally in project units when > plausible m
                    if scale_pow == 1 and l_scale < 0.05 and val > 50.0:
                        val *= l_scale
                    elif scale_pow == 2 and l_scale < 0.05 and val > 10000.0:
                        val *= l_scale * l_scale
                    elif scale_pow == 3 and l_scale < 0.05 and val > 100000.0:
                        val *= l_scale ** 3
                    return round(float(val), 5)
            return 0.0

        length_m = _pick(("length", "perimeter", "overalllength"), scale_pow=1)
        width_m = _pick(("width", "thickness", "depth", "overallwidth"), scale_pow=1)
        height_m = _pick(("height", "overallheight", "clearheight"), scale_pow=1)

        # Direct OverallHeight / OverallWidth attributes on IFCDOOR / IFCWINDOW (indices 8, 9 in IFC2x3/IFC4)
        if etype in ("IFCDOOR", "IFCDOORSTANDARDCASE", "IFCWINDOW", "IFCWINDOWSTANDARDCASE"):
            if height_m <= 0 and len(parts) > 8:
                oh = _parse_float(parts[8])
                if oh is not None and oh > 0:
                    height_m = round(oh * l_scale if (l_scale < 0.05 and oh > 20.0) else oh, 4)
            if width_m <= 0 and len(parts) > 9:
                ow = _parse_float(parts[9])
                if ow is not None and ow > 0:
                    width_m = round(ow * l_scale if (l_scale < 0.05 and ow > 20.0) else ow, 4)

        net_area_m2 = _pick(
            ("netarea", "netsidearea", "netfootprintarea", "area", "grossarea", "grosssidearea", "grossfootprintarea"),
            scale_pow=2,
        )
        if net_area_m2 <= 0 and width_m > 0 and height_m > 0 and etype in (
            "IFCDOOR",
            "IFCDOORSTANDARDCASE",
            "IFCWINDOW",
            "IFCWINDOWSTANDARDCASE",
        ):
            net_area_m2 = round(width_m * height_m, 4)

        net_volume_m3 = _pick(("netvolume", "volume", "grossvolume"), scale_pow=3)
        if net_volume_m3 <= 0 and net_area_m2 > 0 and width_m > 0 and "WALL" in etype:
            net_volume_m3 = round(net_area_m2 * width_m, 5)

        has_quantified_geom = bool(net_volume_m3 > 0 or net_area_m2 > 0 or length_m > 0)

        raw_elements.append({
            "global_id": gid,
            "ifc_class": canonical_cls,
            "type_name": tname,
            "class_type_key": f"{canonical_cls}::{tname}",
            "name": raw_name or tname,
            "storey": storey_name,
            "storey_elevation_m": storey_elev,
            "source_file": spath.name,
            "net_volume_m3": net_volume_m3,
            "net_area_m2": net_area_m2,
            "total_surface_area_m2": net_area_m2,
            "length_m": length_m,
            "width_or_thk_m": width_m,
            "height_m": height_m,
            "bbox_3d_m": [0.0] * 6,
            "verts_2d": [],
            "qto_pset_values": qvals,
            "has_qto_pset": has_qto,
            "has_geometry": has_quantified_geom,
        })

    return schema, storeys_out, raw_elements
