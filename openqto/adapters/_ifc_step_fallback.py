"""Pure-Python ISO 10303-21 (STEP) IFC fallback parser for offline sandboxes without ifcopenshell."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

_ENTITY_LINE_RE = re.compile(r"^#(\d+)\s*=\s*([A-Z0-9_]+)\s*\((.*)\)\s*$", re.DOTALL)
_SCHEMA_RE = re.compile(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']+)'", re.IGNORECASE)
_STEP_SCAN_RE = re.compile(r"'(?:''|[^'])*'|/\*[\s\S]*?\*/|;")
_STEP_ESC_RE = re.compile(
    r"\\\\"
    r"|\\X2\\([0-9A-Fa-f]+)\\X0\\"
    r"|\\X4\\([0-9A-Fa-f]+)\\X0\\"
    r"|\\X\\([0-9A-Fa-f]{2})"
    r"|\\P([A-I])\\"
    r"|\\S\\(.)"
)
_REF_RE = re.compile(r"#(\d+)")
_NUM_RE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_INT_RE = re.compile(r"\d+")
_TYPED_VAL_RE = re.compile(r"^([A-Z0-9_]+)\(([^()]+)\)$")

_ISO_8859_MAP: dict[str, str] = {
    "A": "iso-8859-1",
    "B": "iso-8859-2",
    "C": "iso-8859-3",
    "D": "iso-8859-4",
    "E": "iso-8859-5",
    "F": "iso-8859-6",
    "G": "iso-8859-7",
    "H": "iso-8859-8",
    "I": "iso-8859-9",
}

# Standard IFC2x3 / IFC4 / IFC4.3 building, MEP, structural, facade & civil/infra element classes
_IFC_ELEMENT_CLASSES: dict[str, str] = {
    # Architectural & Structural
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
    "IFCDEEPFOUNDATION": "IfcDeepFoundation",
    "IFCCAISSONFOUNDATION": "IfcCaissonFoundation",
    "IFCPLATE": "IfcPlate",
    "IFCPLATESTANDARDCASE": "IfcPlateStandardCase",
    "IFCMEMBER": "IfcMember",
    "IFCMEMBERSTANDARDCASE": "IfcMemberStandardCase",
    "IFCCURTAINWALL": "IfcCurtainWall",
    "IFCRAILING": "IfcRailing",
    "IFCCHIMNEY": "IfcChimney",
    "IFCSHADINGDEVICE": "IfcShadingDevice",
    "IFCBUILTELEMENT": "IfcBuiltElement",
    "IFCBUILDINGELEMENTPROXY": "IfcBuildingElementProxy",
    "IFCELEMENTASSEMBLY": "IfcElementAssembly",
    "IFCDISCRETEACCESSORY": "IfcDiscreteAccessory",
    "IFCBEARING": "IfcBearing",
    "IFCVIBRATIONISOLATOR": "IfcVibrationIsolator",
    "IFCVIBRATIONDAMPER": "IfcVibrationDamper",
    "IFCFURNISHINGELEMENT": "IfcFurnishingElement",
    "IFCFURNITURE": "IfcFurniture",
    "IFCSYSTEMFURNITUREELEMENT": "IfcSystemFurnitureElement",
    "IFCTRANSPORTELEMENT": "IfcTransportElement",
    "IFCREINFORCINGELEMENT": "IfcReinforcingElement",
    "IFCREINFORCINGBAR": "IfcReinforcingBar",
    "IFCREINFORCINGMESH": "IfcReinforcingMesh",
    "IFCTENDON": "IfcTendon",
    "IFCTENDONANCHOR": "IfcTendonAnchor",
    "IFCTENDONCONDUIT": "IfcTendonConduit",
    "IFCMECHANICALFASTENER": "IfcMechanicalFastener",
    "IFCFASTENER": "IfcFastener",
    # Civil / Infrastructure / Road / Bridge / Rail / Earthworks (IFC4.3)
    "IFCPAVEMENT": "IfcPavement",
    "IFCCOURSE": "IfcCourse",
    "IFCKERB": "IfcKerb",
    "IFCEARTHWORKSFILL": "IfcEarthworksFill",
    "IFCEARTHWORKSCUT": "IfcEarthworksCut",
    "IFCEARTHWORKSELEMENT": "IfcEarthworksElement",
    "IFCSIGN": "IfcSign",
    "IFCSIGNAL": "IfcSignal",
    "IFCCIVILELEMENT": "IfcCivilElement",
    "IFCGEOGRAPHICELEMENT": "IfcGeographicElement",
    "IFCTRACKELEMENT": "IfcTrackElement",
    "IFCRAIL": "IfcRail",
    "IFCSLEEPER": "IfcSleeper",
    "IFCSURFACEFEATURE": "IfcSurfaceFeature",
    "IFCIMPACTPROTECTIONDEVICE": "IfcImpactProtectionDevice",
    "IFCMOORINGDEVICE": "IfcMooringDevice",
    "IFCNAVIGATIONELEMENT": "IfcNavigationElement",
    "IFCGEOTECHNICALSTRATUM": "IfcGeotechnicalStratum",
    "IFCGEOTECHNICALASSEMBLY": "IfcGeotechnicalAssembly",
    "IFCBOREHOLE": "IfcBorehole",
    "IFCGEOMODEL": "IfcGeomodel",
    "IFCGEOSLICE": "IfcGeoslice",
    # MEP / HVAC / Plumbing / Fire / Electrical
    "IFCPIPESEGMENT": "IfcPipeSegment",
    "IFCPIPEFITTING": "IfcPipeFitting",
    "IFCDUCTSEGMENT": "IfcDuctSegment",
    "IFCDUCTFITTING": "IfcDuctFitting",
    "IFCDUCTSILENCER": "IfcDuctSilencer",
    "IFCCABLECARRIERSEGMENT": "IfcCableCarrierSegment",
    "IFCCABLECARRIERFITTING": "IfcCableCarrierFitting",
    "IFCCABLESEGMENT": "IfcCableSegment",
    "IFCCABLEFITTING": "IfcCableFitting",
    "IFCCONVEYORSEGMENT": "IfcConveyorSegment",
    "IFCDISTRIBUTIONCHAMBERELEMENT": "IfcDistributionChamberElement",
    "IFCDISTRIBUTIONCONTROLELEMENT": "IfcDistributionControlElement",
    "IFCDISTRIBUTIONFLOWELEMENT": "IfcDistributionFlowElement",
    "IFCDISTRIBUTIONELEMENT": "IfcDistributionElement",
    "IFCFLOWTERMINAL": "IfcFlowTerminal",
    "IFCFLOWSEGMENT": "IfcFlowSegment",
    "IFCFLOWFITTING": "IfcFlowFitting",
    "IFCFLOWCONTROLLER": "IfcFlowController",
    "IFCFLOWMOVINGDEVICE": "IfcFlowMovingDevice",
    "IFCFLOWSTORAGEDEVICE": "IfcFlowStorageDevice",
    "IFCFLOWTREATMENTDEVICE": "IfcFlowTreatmentDevice",
    "IFCENERGYCONVERSIONDEVICE": "IfcEnergyConversionDevice",
    "IFCSANITARYTERMINAL": "IfcSanitaryTerminal",
    "IFCAIRTERMINAL": "IfcAirTerminal",
    "IFCAIRTERMINALBOX": "IfcAirTerminalBox",
    "IFCFIRESUPPRESSIONTERMINAL": "IfcFireSuppressionTerminal",
    "IFCWASTETERMINAL": "IfcWasteTerminal",
    "IFCSTACKTERMINAL": "IfcStackTerminal",
    "IFCLIQUIDTERMINAL": "IfcLiquidTerminal",
    "IFCLIGHTFIXTURE": "IfcLightFixture",
    "IFCLAMP": "IfcLamp",
    "IFCOUTLET": "IfcOutlet",
    "IFCSWITCHINGDEVICE": "IfcSwitchingDevice",
    "IFCJUNCTIONBOX": "IfcJunctionBox",
    "IFCPROTECTIVEDEVICE": "IfcProtectiveDevice",
    "IFCPROTECTIVEDEVICETRIPPINGUNIT": "IfcProtectiveDeviceTrippingUnit",
    "IFCELECTRICDISTRIBUTIONBOARD": "IfcElectricDistributionBoard",
    "IFCELECTRICAPPLIANCE": "IfcElectricAppliance",
    "IFCELECTRICGENERATOR": "IfcElectricGenerator",
    "IFCELECTRICMOTOR": "IfcElectricMotor",
    "IFCELECTRICTIMECONTROL": "IfcElectricTimeControl",
    "IFCELECTRICFLOWSTORAGEDEVICE": "IfcElectricFlowStorageDevice",
    "IFCELECTRICFLOWTREATMENTDEVICE": "IfcElectricFlowTreatmentDevice",
    "IFCAUDIOVISUALAPPLIANCE": "IfcAudioVisualAppliance",
    "IFCCOMMUNICATIONSAPPLIANCE": "IfcCommunicationsAppliance",
    "IFCMOBILETELECOMMUNICATIONSAPPLIANCE": "IfcMobileTelecommunicationsAppliance",
    "IFCTRANSFORMER": "IfcTransformer",
    "IFCSOLARDEVICE": "IfcSolarDevice",
    "IFCMOTORCONNECTION": "IfcMotorConnection",
    "IFCVALVE": "IfcValve",
    "IFCDAMPER": "IfcDamper",
    "IFCFLOWMETER": "IfcFlowMeter",
    "IFCPUMP": "IfcPump",
    "IFCFAN": "IfcFan",
    "IFCCOMPRESSOR": "IfcCompressor",
    "IFCTANK": "IfcTank",
    "IFCBOILER": "IfcBoiler",
    "IFCCHILLER": "IfcChiller",
    "IFCCOIL": "IfcCoil",
    "IFCCONDENSER": "IfcCondenser",
    "IFCCOOLEDBEAM": "IfcCooledBeam",
    "IFCCOOLINGTOWER": "IfcCoolingTower",
    "IFCEVAPORATIVECOOLER": "IfcEvaporativeCooler",
    "IFCEVAPORATOR": "IfcEvaporator",
    "IFCHEATEXCHANGER": "IfcHeatExchanger",
    "IFCHUMIDIFIER": "IfcHumidifier",
    "IFCTUBEBUNDLE": "IfcTubeBundle",
    "IFCBURNER": "IfcBurner",
    "IFCAIRTOAIRHEATRECOVERY": "IfcAirToAirHeatRecovery",
    "IFCSPACEHEATER": "IfcSpaceHeater",
    "IFCUNITARYEQUIPMENT": "IfcUnitaryEquipment",
    "IFCUNITARYCONTROLELEMENT": "IfcUnitaryControlElement",
    "IFCFILTER": "IfcFilter",
    "IFCINTERCEPTOR": "IfcInterceptor",
    "IFCMEDICALDEVICE": "IfcMedicalDevice",
    "IFCACTUATOR": "IfcActuator",
    "IFCALARM": "IfcAlarm",
    "IFCCONTROLLER": "IfcController",
    "IFCFLOWINSTRUMENT": "IfcFlowInstrument",
    "IFCSENSOR": "IfcSensor",
}

_SPATIAL_CONTAINER_CLASSES: frozenset[str] = frozenset(
    {
        "IFCBUILDINGSTOREY",
        "IFCBRIDGEPART",
        "IFCROADPART",
        "IFCFACILITYPART",
        "IFCRAILWAYPART",
        "IFCMARINEPART",
        "IFCSITE",
        "IFCBUILDING",
        "IFCBRIDGE",
        "IFCROAD",
        "IFCRAILWAY",
        "IFCMARINEFACILITY",
        "IFCFACILITY",
        "IFCSPATIALZONE",
        "IFCSPACE",
    }
)

_STOREY_REPORT_EXCLUDE: frozenset[str] = frozenset({"IFCPROJECT", "IFCSITE", "IFCBUILDING", "IFCSPACE"})

_PREFIX_SCALE: dict[str, float] = {
    "EXA": 1e18,
    "PETA": 1e15,
    "TERA": 1e12,
    "GIGA": 1e9,
    "MEGA": 1e6,
    "KILO": 1e3,
    "HECTO": 1e2,
    "DECA": 1e1,
    "DECI": 1e-1,
    "CENTI": 1e-2,
    "MILLI": 1e-3,
    "MICRO": 1e-6,
    "NANO": 1e-9,
    "PICO": 1e-12,
}

_CONV_NAME_FALLBACK: dict[str, float] = {
    "FOOT": 0.3048,
    "FEET": 0.3048,
    "US SURVEY FOOT": 1200.0 / 3937.0,
    "INCH": 0.0254,
    "INCHES": 0.0254,
    "YARD": 0.9144,
    "MILE": 1609.344,
    "SQUARE FOOT": 0.09290304,
    "SQUARE_FOOT": 0.09290304,
    "SQUARE INCH": 0.00064516,
    "SQUARE_INCH": 0.00064516,
    "SQUARE YARD": 0.83612736,
    "SQUARE_YARD": 0.83612736,
    "CUBIC FOOT": 0.028316846592,
    "CUBIC_FOOT": 0.028316846592,
    "CUBIC INCH": 1.6387064e-5,
    "CUBIC_INCH": 1.6387064e-5,
    "CUBIC YARD": 0.764554857984,
    "CUBIC_YARD": 0.764554857984,
    "POUND": 453.59237,
    "POUND MASS": 453.59237,
}


def _decode_step_str(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        s = s[1:-1].replace("''", "'")
    if "\\" not in s:
        return s

    out: list[str] = []
    pos = 0
    codepage = "iso-8859-1"
    for m in _STEP_ESC_RE.finditer(s):
        if m.start() > pos:
            out.append(s[pos : m.start()])
        tok = m.group(0)
        if tok == "\\\\":
            out.append("\\")
        elif m.group(1) is not None:
            try:
                out.append(bytes.fromhex(m.group(1)).decode("utf-16-be"))
            except Exception:
                out.append(tok)
        elif m.group(2) is not None:
            try:
                out.append(bytes.fromhex(m.group(2)).decode("utf-32-be"))
            except Exception:
                out.append(tok)
        elif m.group(3) is not None:
            try:
                out.append(chr(int(m.group(3), 16)))
            except Exception:
                out.append(tok)
        elif m.group(4) is not None:
            codepage = _ISO_8859_MAP.get(m.group(4), "iso-8859-1")
        elif m.group(5) is not None:
            ch_ord = ord(m.group(5))
            val = ch_ord + 0x80
            if val <= 0xFF:
                out.append(bytes([val]).decode(codepage, errors="replace"))
            else:
                out.append(m.group(5))
        pos = m.end()
    if pos < len(s):
        out.append(s[pos:])
    return "".join(out)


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


def _parse_typed_float(token: str) -> tuple[str, float | None]:
    """Returns (wrapper_type_upper_or_empty, float_or_None)."""
    t = token.strip()
    if not t or t in ("$", "*"):
        return "", None
    wrapper = ""
    m = _TYPED_VAL_RE.match(t)
    if m:
        wrapper = m.group(1).upper()
        t = m.group(2).strip()
    try:
        v = float(t)
        return wrapper, (v if math.isfinite(v) else None)
    except ValueError:
        return wrapper, None


def _parse_float(token: str) -> float | None:
    _, v = _parse_typed_float(token)
    return v


def _parse_refs(token: str) -> list[int]:
    return [int(m) for m in _REF_RE.findall(token)]


def _iter_step_statements(raw_text: str) -> tuple[str, dict[int, tuple[str, str]]]:
    """Single-pass ISO 10303-21 lexer handling /* ... */ comments and quoted strings cleanly."""
    if "\x00" in raw_text:
        raise ValueError("Invalid IFC STEP file: binary NUL byte detected.")

    schema = "IFC4"
    entities: dict[int, tuple[str, str]] = {}
    section = ""
    saw_iso = False
    saw_data = False
    saw_data_endsec = False

    stmt_chunks: list[str] = []
    pos = 0
    for m in _STEP_SCAN_RE.finditer(raw_text):
        start, end = m.span()
        if start > pos:
            chunk = raw_text[pos:start].replace("\r", " ").replace("\n", " ")
            stmt_chunks.append(chunk)
        tok = m.group(0)
        if tok == ";":
            stmt = "".join(stmt_chunks).strip()
            stmt_chunks = []
            if stmt:
                up = stmt.upper()
                if not saw_iso and up == "ISO-10303-21":
                    saw_iso = True
                elif up == "HEADER":
                    section = "HEADER"
                elif up == "DATA":
                    section = "DATA"
                    saw_data = True
                elif up == "ENDSEC":
                    if section == "DATA":
                        saw_data_endsec = True
                    section = ""
                elif section == "HEADER":
                    if up.startswith("FILE_SCHEMA"):
                        sm = _SCHEMA_RE.search(stmt)
                        if sm:
                            schema = sm.group(1)
                elif section == "DATA" and stmt.startswith("#"):
                    em = _ENTITY_LINE_RE.match(stmt)
                    if em:
                        entities[int(em.group(1))] = (em.group(2).upper(), em.group(3))
        elif tok.startswith("/*"):
            stmt_chunks.append(" ")
        else:
            # Quoted STEP string literal: keep verbatim (including internal ; or /* or ENDSEC;)
            stmt_chunks.append(tok)
        pos = end

    tail = raw_text[pos:]
    if "/*" in tail or "'" in tail:
        raise ValueError("Invalid or truncated IFC STEP file: unclosed comment or string literal.")
    if not saw_iso or not saw_data:
        raise ValueError("Invalid IFC STEP file: missing ISO-10303-21 header or DATA section.")
    if not saw_data_endsec:
        raise ValueError("Truncated IFC STEP file: missing closing ENDSEC; for DATA section.")

    return schema, entities


def _resolve_named_unit_scale(unit_eid: int, entities: dict[int, tuple[str, str]]) -> tuple[str, float]:
    """Resolves an IFCSIUNIT or IFCCONVERSIONBASEDUNIT chain to (unit_type, scale_to_si).

    Length -> m, Area -> m2, Volume -> m3, Mass -> g (matching ifcopenshell.util.unit).
    """
    scale = 1.0
    unit_type = ""
    cur = unit_eid
    visited: set[int] = set()

    while cur in entities and cur not in visited:
        visited.add(cur)
        etype, args_raw = entities[cur]
        parts = _split_top_level(args_raw)
        if etype == "IFCCONVERSIONBASEDUNIT":
            if len(parts) > 1 and not unit_type:
                unit_type = parts[1].strip(".").upper()
            uname = _decode_step_str(parts[2]).strip().upper() if len(parts) > 2 else ""
            cf_refs = _parse_refs(parts[3]) if len(parts) > 3 else []
            if cf_refs and cf_refs[0] in entities and entities[cf_refs[0]][0] == "IFCMEASUREWITHUNIT":
                mwu_parts = _split_top_level(entities[cf_refs[0]][1])
                factor = _parse_float(mwu_parts[0]) if len(mwu_parts) > 0 else None
                base_refs = _parse_refs(mwu_parts[1]) if len(mwu_parts) > 1 else []
                if factor is not None and factor > 0:
                    scale *= factor
                    if base_refs:
                        cur = base_refs[0]
                        continue
            # Name-based fallback if MeasureWithUnit is missing or unresolvable
            fb = _CONV_NAME_FALLBACK.get(uname)
            if fb is not None:
                return unit_type, scale * fb
            break
        if etype == "IFCSIUNIT":
            if len(parts) > 1 and not unit_type:
                unit_type = parts[1].strip(".").upper()
            pref = parts[2].strip(".").upper() if len(parts) > 2 else ""
            name = parts[3].strip(".").upper().replace("METER", "METRE") if len(parts) > 3 else ""
            pref_mult = _PREFIX_SCALE.get(pref, 1.0)
            if name == "SQUARE_METRE":
                scale *= pref_mult**2
            elif name == "CUBIC_METRE":
                scale *= pref_mult**3
            else:
                scale *= pref_mult
            return unit_type, scale
        break

    return unit_type, scale


def _detect_unit_scales(entities: dict[int, tuple[str, str]]) -> dict[str, float]:
    """Deterministically resolves LENGTH, AREA, VOLUME, and MASS (to kg) scales from IFCUNITASSIGNMENT."""
    assigned_unit_ids: list[int] = []

    # 1. Prefer IFCPROJECT.UnitsInContext -> IFCUNITASSIGNMENT
    for etype, args_raw in entities.values():
        if etype == "IFCPROJECT":
            parts = _split_top_level(args_raw)
            if len(parts) > 8:
                urefs = _parse_refs(parts[8])
                if urefs and urefs[0] in entities and entities[urefs[0]][0] == "IFCUNITASSIGNMENT":
                    assigned_unit_ids = _parse_refs(entities[urefs[0]][1])
                    break

    # 2. Any IFCUNITASSIGNMENT if IFCPROJECT missing
    if not assigned_unit_ids:
        for etype, args_raw in entities.values():
            if etype == "IFCUNITASSIGNMENT":
                assigned_unit_ids = _parse_refs(args_raw)
                break

    found: dict[str, float] = {}
    if assigned_unit_ids:
        for uid in assigned_unit_ids:
            utype, uscale = _resolve_named_unit_scale(uid, entities)
            if utype in ("LENGTHUNIT", "AREAUNIT", "VOLUMEUNIT", "MASSUNIT") and uscale > 0:
                found[utype] = uscale
    else:
        # 3. Minimal STEP fixture without IFCUNITASSIGNMENT: ignore CRS units & MWU base units
        excluded_ids: set[int] = set()
        for etype, args_raw in entities.values():
            if etype == "IFCPROJECTEDCRS":
                excluded_ids.update(_parse_refs(args_raw))
            elif etype == "IFCMEASUREWITHUNIT":
                mwu_parts = _split_top_level(args_raw)
                if len(mwu_parts) > 1:
                    excluded_ids.update(_parse_refs(mwu_parts[1]))

        # Check IFCCONVERSIONBASEDUNIT first so Imperial is never shadowed by base SI units
        for pass_type in ("IFCCONVERSIONBASEDUNIT", "IFCSIUNIT"):
            for eid, (etype, _) in entities.items():
                if etype != pass_type or eid in excluded_ids:
                    continue
                utype, uscale = _resolve_named_unit_scale(eid, entities)
                if utype in ("LENGTHUNIT", "AREAUNIT", "VOLUMEUNIT", "MASSUNIT") and utype not in found and uscale > 0:
                    found[utype] = uscale

    l_scale = found.get("LENGTHUNIT", 1.0)
    a_scale = found.get("AREAUNIT", l_scale**2)
    v_scale = found.get("VOLUMEUNIT", l_scale**3)
    m_scale_kg = (found["MASSUNIT"] / 1000.0) if "MASSUNIT" in found else 1.0
    return {
        "length": l_scale,
        "area": a_scale,
        "volume": v_scale,
        "mass_kg": m_scale_kg,
    }


def _vec3_add(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _vec3_sub(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vec3_dot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vec3_cross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _vec3_norm(a: tuple[float, float, float]) -> float:
    return math.sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2])


def _vec3_unit(
    a: tuple[float, float, float],
    default: tuple[float, float, float],
) -> tuple[float, float, float]:
    n = _vec3_norm(a)
    if n <= 1e-12:
        return default
    return (a[0] / n, a[1] / n, a[2] / n)


def _mat3_mul_vec(
    m: tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]],
    v: tuple[float, float, float],
) -> tuple[float, float, float]:
    return (
        m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
        m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
        m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2],
    )


def _mat3_mul(
    a: tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]],
    b: tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]],
) -> tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]:
    return (
        (
            a[0][0] * b[0][0] + a[0][1] * b[1][0] + a[0][2] * b[2][0],
            a[0][0] * b[0][1] + a[0][1] * b[1][1] + a[0][2] * b[2][1],
            a[0][0] * b[0][2] + a[0][1] * b[1][2] + a[0][2] * b[2][2],
        ),
        (
            a[1][0] * b[0][0] + a[1][1] * b[1][0] + a[1][2] * b[2][0],
            a[1][0] * b[0][1] + a[1][1] * b[1][1] + a[1][2] * b[2][1],
            a[1][0] * b[0][2] + a[1][1] * b[1][2] + a[1][2] * b[2][2],
        ),
        (
            a[2][0] * b[0][0] + a[2][1] * b[1][0] + a[2][2] * b[2][0],
            a[2][0] * b[0][1] + a[2][1] * b[1][1] + a[2][2] * b[2][1],
            a[2][0] * b[0][2] + a[2][1] * b[1][2] + a[2][2] * b[2][2],
        ),
    )


_IDENT_MAT3 = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
_ZERO_VEC3 = (0.0, 0.0, 0.0)


def _parse_cartesian_point(eid: int, entities: dict[int, tuple[str, str]], l_scale: float) -> tuple[float, float, float]:
    ent = entities.get(eid)
    if not ent or ent[0] != "IFCCARTESIANPOINT":
        return _ZERO_VEC3
    nums = [float(x) for x in _NUM_RE.findall(ent[1])]
    x = nums[0] * l_scale if len(nums) > 0 else 0.0
    y = nums[1] * l_scale if len(nums) > 1 else 0.0
    z = nums[2] * l_scale if len(nums) > 2 else 0.0
    return (x, y, z)


def _parse_direction(
    eid: int,
    entities: dict[int, tuple[str, str]],
    default: tuple[float, float, float],
) -> tuple[float, float, float]:
    ent = entities.get(eid)
    if not ent or ent[0] != "IFCDIRECTION":
        return default
    nums = [float(x) for x in _NUM_RE.findall(ent[1])]
    dx = nums[0] if len(nums) > 0 else default[0]
    dy = nums[1] if len(nums) > 1 else default[1]
    dz = nums[2] if len(nums) > 2 else (0.0 if len(nums) == 2 else default[2])
    return _vec3_unit((dx, dy, dz), default)


def _parse_axis2_placement(
    eid: int,
    entities: dict[int, tuple[str, str]],
    l_scale: float,
) -> tuple[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]], tuple[float, float, float]]:
    ent = entities.get(eid)
    if not ent:
        return _IDENT_MAT3, _ZERO_VEC3
    etype, args_raw = ent
    parts = _split_top_level(args_raw)
    loc_refs = _parse_refs(parts[0]) if len(parts) > 0 else []
    origin = _parse_cartesian_point(loc_refs[0], entities, l_scale) if loc_refs else _ZERO_VEC3

    if etype == "IFCAXIS2PLACEMENT2D":
        ref_refs = _parse_refs(parts[1]) if len(parts) > 1 else []
        rx = _parse_direction(ref_refs[0], entities, (1.0, 0.0, 0.0)) if ref_refs else (1.0, 0.0, 0.0)
        ux = _vec3_unit((rx[0], rx[1], 0.0), (1.0, 0.0, 0.0))
        uy = (-ux[1], ux[0], 0.0)
        uz = (0.0, 0.0, 1.0)
        rot = ((ux[0], uy[0], uz[0]), (ux[1], uy[1], uz[1]), (ux[2], uy[2], uz[2]))
        return rot, origin

    if etype == "IFCAXIS2PLACEMENT3D":
        axis_refs = _parse_refs(parts[1]) if len(parts) > 1 else []
        ref_refs = _parse_refs(parts[2]) if len(parts) > 2 else []
        uz = _parse_direction(axis_refs[0], entities, (0.0, 0.0, 1.0)) if axis_refs else (0.0, 0.0, 1.0)
        ref_d = _parse_direction(ref_refs[0], entities, (1.0, 0.0, 0.0)) if ref_refs else (1.0, 0.0, 0.0)
        # Orthogonalize ref_d against uz
        proj = _vec3_dot(ref_d, uz)
        rx = (ref_d[0] - proj * uz[0], ref_d[1] - proj * uz[1], ref_d[2] - proj * uz[2])
        if _vec3_norm(rx) <= 1e-9:
            alt = (0.0, 1.0, 0.0) if abs(uz[0]) > 0.9 else (1.0, 0.0, 0.0)
            p2 = _vec3_dot(alt, uz)
            rx = (alt[0] - p2 * uz[0], alt[1] - p2 * uz[1], alt[2] - p2 * uz[2])
        ux = _vec3_unit(rx, (1.0, 0.0, 0.0))
        uy = _vec3_unit(_vec3_cross(uz, ux), (0.0, 1.0, 0.0))
        rot = ((ux[0], uy[0], uz[0]), (ux[1], uy[1], uz[1]), (ux[2], uy[2], uz[2]))
        return rot, origin

    return _IDENT_MAT3, origin


def _resolve_placement_xform(
    pid: int,
    entities: dict[int, tuple[str, str]],
    l_scale: float,
    cache: dict[int, tuple[Any, tuple[float, float, float]]],
    seen: set[int] | None = None,
) -> tuple[Any, tuple[float, float, float]]:
    if pid in cache:
        return cache[pid]
    if seen is None:
        seen = set()
    if pid in seen or pid not in entities:
        return _IDENT_MAT3, _ZERO_VEC3
    seen.add(pid)
    etype, args_raw = entities[pid]
    if etype != "IFCLOCALPLACEMENT":
        return _IDENT_MAT3, _ZERO_VEC3
    parts = _split_top_level(args_raw)
    parent_refs = _parse_refs(parts[0]) if len(parts) > 0 else []
    rel_refs = _parse_refs(parts[1]) if len(parts) > 1 else []
    r_loc, t_loc = _parse_axis2_placement(rel_refs[0], entities, l_scale) if rel_refs else (_IDENT_MAT3, _ZERO_VEC3)
    if parent_refs:
        r_par, t_par = _resolve_placement_xform(parent_refs[0], entities, l_scale, cache, seen)
        r_out = _mat3_mul(r_par, r_loc)
        t_out = _vec3_add(t_par, _mat3_mul_vec(r_par, t_loc))
    else:
        r_out, t_out = r_loc, t_loc
    cache[pid] = (r_out, t_out)
    return r_out, t_out


def _polygon_2d_area_perim(pts: list[tuple[float, float]]) -> tuple[float, float]:
    """Origin-shifted shoelace area and closed perimeter for a 2D point ring."""
    if len(pts) < 3:
        return 0.0, 0.0
    x0, y0 = pts[0]
    area2 = 0.0
    perim = 0.0
    n = len(pts)
    for i in range(n):
        ax, ay = pts[i][0] - x0, pts[i][1] - y0
        bx, by = pts[(i + 1) % n][0] - x0, pts[(i + 1) % n][1] - y0
        area2 += ax * by - bx * ay
        perim += math.hypot(bx - ax, by - ay)
    return abs(area2) * 0.5, perim


def _parse_point_list_2d(eid: int, entities: dict[int, tuple[str, str]], l_scale: float) -> list[tuple[float, float]]:
    ent = entities.get(eid)
    if not ent or ent[0] != "IFCCARTESIANPOINTLIST2D":
        return []
    nums = [float(x) * l_scale for x in _NUM_RE.findall(ent[1])]
    return [(nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2)]


def _parse_point_list_3d(
    eid: int,
    entities: dict[int, tuple[str, str]],
    l_scale: float,
) -> list[tuple[float, float, float]]:
    ent = entities.get(eid)
    if not ent or ent[0] != "IFCCARTESIANPOINTLIST3D":
        return []
    nums = [float(x) * l_scale for x in _NUM_RE.findall(ent[1])]
    return [(nums[i], nums[i + 1], nums[i + 2]) for i in range(0, len(nums) - 2, 3)]


def _sample_3pt_arc_2d(
    p0: tuple[float, float],
    pm: tuple[float, float],
    p1: tuple[float, float],
    steps: int = 12,
) -> list[tuple[float, float]]:
    ax, ay = p0
    bx, by = pm
    cx, cy = p1
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return [pm, p1]
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    if r <= 1e-9:
        return [pm, p1]
    a0 = math.atan2(ay - uy, ax - ux)
    am = math.atan2(by - uy, bx - ux)
    a1 = math.atan2(cy - uy, cx - ux)

    def _norm_pos(ang: float) -> float:
        return (ang - a0) % (2.0 * math.pi)

    dm = _norm_pos(am)
    d1 = _norm_pos(a1)
    if dm <= d1:
        sweep = d1
    else:
        sweep = d1 - 2.0 * math.pi
    pts: list[tuple[float, float]] = []
    for i in range(1, steps + 1):
        ang = a0 + sweep * (i / steps)
        pts.append((ux + r * math.cos(ang), uy + r * math.sin(ang)))
    return pts


def _parse_curve_2d(
    cid: int,
    entities: dict[int, tuple[str, str]],
    l_scale: float,
) -> list[tuple[float, float]]:
    ent = entities.get(cid)
    if not ent:
        return []
    etype, args_raw = ent
    if etype == "IFCPOLYLINE":
        pts = [_parse_cartesian_point(pid, entities, l_scale)[:2] for pid in _parse_refs(args_raw)]
        return pts
    if etype == "IFCINDEXEDPOLYCURVE":
        parts = _split_top_level(args_raw)
        pl_refs = _parse_refs(parts[0]) if len(parts) > 0 else []
        if not pl_refs:
            return []
        base_pts = _parse_point_list_2d(pl_refs[0], entities, l_scale)
        if not base_pts:
            return []
        seg_raw = parts[1].strip() if len(parts) > 1 else "$"
        if seg_raw in ("$", "", "()"):
            return base_pts
        # Parse IFCLINEINDEX(...) and IFCARCINDEX(...)
        out_pts: list[tuple[float, float]] = []
        for sm in re.finditer(r"(IFCLINEINDEX|IFCARCINDEX)\s*\(([^()]+)\)", seg_raw, re.IGNORECASE):
            kind = sm.group(1).upper()
            idxs = [int(i) - 1 for i in _INT_RE.findall(sm.group(2))]
            valid_pts = [base_pts[i] for i in idxs if 0 <= i < len(base_pts)]
            if not valid_pts:
                continue
            if kind == "IFCARCINDEX" and len(valid_pts) == 3:
                if not out_pts:
                    out_pts.append(valid_pts[0])
                out_pts.extend(_sample_3pt_arc_2d(valid_pts[0], valid_pts[1], valid_pts[2]))
            else:
                if out_pts and valid_pts and math.hypot(out_pts[-1][0] - valid_pts[0][0], out_pts[-1][1] - valid_pts[0][1]) < 1e-7:
                    out_pts.extend(valid_pts[1:])
                else:
                    out_pts.extend(valid_pts)
        return out_pts or base_pts
    if etype == "IFCCOMPOSITECURVE":
        parts = _split_top_level(args_raw)
        seg_refs = _parse_refs(parts[0]) if len(parts) > 0 else []
        pts: list[tuple[float, float]] = []
        for sref in seg_refs:
            sent = entities.get(sref)
            if not sent:
                continue
            sparts = _split_top_level(sent[1])
            parent_curve = _parse_refs(sparts[2]) if len(sparts) > 2 else []
            if parent_curve:
                sub = _parse_curve_2d(parent_curve[0], entities, l_scale)
                if sub:
                    if pts and math.hypot(pts[-1][0] - sub[0][0], pts[-1][1] - sub[0][1]) < 1e-7:
                        pts.extend(sub[1:])
                    else:
                        pts.extend(sub)
        return pts
    if etype == "IFCCIRCLE":
        parts = _split_top_level(args_raw)
        pos_refs = _parse_refs(parts[0]) if len(parts) > 0 else []
        rad = (_parse_float(parts[1]) or 0.0) * l_scale if len(parts) > 1 else 0.0
        if rad <= 0:
            return []
        _, orig = _parse_axis2_placement(pos_refs[0], entities, l_scale) if pos_refs else (_IDENT_MAT3, _ZERO_VEC3)
        return [
            (orig[0] + rad * math.cos(2.0 * math.pi * i / 32), orig[1] + rad * math.sin(2.0 * math.pi * i / 32))
            for i in range(32)
        ]
    return []


def _curve_length_3d(cid: int, entities: dict[int, tuple[str, str]], l_scale: float) -> float:
    """Computes exact 3D curve length for directrix curves (IfcPolyline, IfcTrimmedCurve, IfcCompositeCurve)."""
    ent = entities.get(cid)
    if not ent:
        return 0.0
    etype, args_raw = ent
    if etype == "IFCPOLYLINE":
        pts = [_parse_cartesian_point(pid, entities, l_scale) for pid in _parse_refs(args_raw)]
        return sum(_vec3_norm(_vec3_sub(pts[i + 1], pts[i])) for i in range(len(pts) - 1))
    if etype == "IFCINDEXEDPOLYCURVE":
        parts = _split_top_level(args_raw)
        pl_refs = _parse_refs(parts[0]) if len(parts) > 0 else []
        if not pl_refs:
            return 0.0
        pl_ent = entities.get(pl_refs[0])
        if pl_ent and pl_ent[0] == "IFCCARTESIANPOINTLIST3D":
            pts3 = _parse_point_list_3d(pl_refs[0], entities, l_scale)
            return sum(_vec3_norm(_vec3_sub(pts3[i + 1], pts3[i])) for i in range(len(pts3) - 1))
        pts2 = _parse_curve_2d(cid, entities, l_scale)
        return sum(math.hypot(pts2[i + 1][0] - pts2[i][0], pts2[i + 1][1] - pts2[i][1]) for i in range(len(pts2) - 1))
    if etype == "IFCTRIMMEDCURVE":
        parts = _split_top_level(args_raw)
        basis_refs = _parse_refs(parts[0]) if len(parts) > 0 else []
        if not basis_refs or basis_refs[0] not in entities:
            return 0.0
        btype, bargs = entities[basis_refs[0]]
        if btype == "IFCCIRCLE":
            bparts = _split_top_level(bargs)
            rad = (_parse_float(bparts[1]) or 0.0) * l_scale if len(bparts) > 1 else 0.0
            if rad <= 0:
                return 0.0
            # Parse trim1, trim2 (either IFCPARAMETERVALUE(angle) or point refs)
            t1_vals = [float(x) for x in _NUM_RE.findall(parts[1])] if len(parts) > 1 else []
            t2_vals = [float(x) for x in _NUM_RE.findall(parts[2])] if len(parts) > 2 else []
            t1_refs = _parse_refs(parts[1]) if len(parts) > 1 else []
            t2_refs = _parse_refs(parts[2]) if len(parts) > 2 else []
            sense = (parts[3].strip(".").upper() != "F") if len(parts) > 3 else True
            if t1_refs and t2_refs:
                pos_refs = _parse_refs(bparts[0]) if len(bparts) > 0 else []
                rot, orig = _parse_axis2_placement(pos_refs[0], entities, l_scale) if pos_refs else (_IDENT_MAT3, _ZERO_VEC3)
                p1 = _vec3_sub(_parse_cartesian_point(t1_refs[0], entities, l_scale), orig)
                p2 = _vec3_sub(_parse_cartesian_point(t2_refs[0], entities, l_scale), orig)
                ux = (rot[0][0], rot[1][0], rot[2][0])
                uy = (rot[0][1], rot[1][1], rot[2][1])
                a1 = math.atan2(_vec3_dot(p1, uy), _vec3_dot(p1, ux))
                a2 = math.atan2(_vec3_dot(p2, uy), _vec3_dot(p2, ux))
                sweep = (a2 - a1) % (2.0 * math.pi) if sense else (a1 - a2) % (2.0 * math.pi)
                if sweep < 1e-6:
                    sweep = 2.0 * math.pi
                return rad * sweep
            if t1_vals and t2_vals:
                p1v, p2v = t1_vals[-1], t2_vals[-1]
                # IFC plane angles may be degrees (> 2*pi+0.1 or standard degrees) or radians
                diff = abs(p2v - p1v)
                if max(abs(p1v), abs(p2v)) > 2.0 * math.pi + 0.1:
                    diff = math.radians(diff)
                if diff > 2.0 * math.pi:
                    diff = diff % (2.0 * math.pi)
                return rad * diff
            return 2.0 * math.pi * rad
        if btype == "IFCLINE":
            t1_refs = _parse_refs(parts[1]) if len(parts) > 1 else []
            t2_refs = _parse_refs(parts[2]) if len(parts) > 2 else []
            if t1_refs and t2_refs:
                p1 = _parse_cartesian_point(t1_refs[0], entities, l_scale)
                p2 = _parse_cartesian_point(t2_refs[0], entities, l_scale)
                return _vec3_norm(_vec3_sub(p2, p1))
    if etype == "IFCCOMPOSITECURVE":
        parts = _split_top_level(args_raw)
        seg_refs = _parse_refs(parts[0]) if len(parts) > 0 else []
        total = 0.0
        for sref in seg_refs:
            sent = entities.get(sref)
            if not sent:
                continue
            sparts = _split_top_level(sent[1])
            pc = _parse_refs(sparts[2]) if len(sparts) > 2 else []
            if pc:
                total += _curve_length_3d(pc[0], entities, l_scale)
        return total
    return 0.0


def _evaluate_profile_2d(
    pid: int,
    entities: dict[int, tuple[str, str]],
    l_scale: float,
) -> dict[str, Any] | None:
    """Evaluates an IFC 2D profile definition, returning area, outer_perim, pts_2d, dims."""
    ent = entities.get(pid)
    if not ent:
        return None
    etype, args_raw = ent
    parts = _split_top_level(args_raw)

    pos_rot = _IDENT_MAT3
    pos_orig = _ZERO_VEC3
    if etype in (
        "IFCRECTANGLEPROFILEDEF",
        "IFCRECTANGLEHOLLOWPROFILEDEF",
        "IFCCIRCLEPROFILEDEF",
        "IFCCIRCLEHOLLOWPROFILEDEF",
        "IFCISHAPEPROFILEDEF",
    ):
        pos_refs = _parse_refs(parts[2]) if len(parts) > 2 else []
        if pos_refs:
            pos_rot, pos_orig = _parse_axis2_placement(pos_refs[0], entities, l_scale)

    def _xform_2d(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        for x, y in pts:
            wx = pos_rot[0][0] * x + pos_rot[0][1] * y + pos_orig[0]
            wy = pos_rot[1][0] * x + pos_rot[1][1] * y + pos_orig[1]
            out.append((wx, wy))
        return out

    if etype == "IFCRECTANGLEPROFILEDEF" and len(parts) >= 5:
        xd = (_parse_float(parts[3]) or 0.0) * l_scale
        yd = (_parse_float(parts[4]) or 0.0) * l_scale
        if xd <= 0 or yd <= 0:
            return None
        hx, hy = xd * 0.5, yd * 0.5
        pts = _xform_2d([(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)])
        return {
            "area": xd * yd,
            "outer_perim": 2.0 * (xd + yd),
            "span_major": max(xd, yd),
            "span_minor": min(xd, yd),
            "pts": pts,
            "is_rect": True,
            "is_hollow": False,
        }

    if etype == "IFCRECTANGLEHOLLOWPROFILEDEF" and len(parts) >= 6:
        xd = (_parse_float(parts[3]) or 0.0) * l_scale
        yd = (_parse_float(parts[4]) or 0.0) * l_scale
        wt = (_parse_float(parts[5]) or 0.0) * l_scale
        if xd <= 0 or yd <= 0:
            return None
        ix = max(0.0, xd - 2.0 * wt)
        iy = max(0.0, yd - 2.0 * wt)
        hx, hy = xd * 0.5, yd * 0.5
        pts = _xform_2d([(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)])
        return {
            "area": max(0.0, xd * yd - ix * iy),
            "outer_perim": 2.0 * (xd + yd),
            "span_major": max(xd, yd),
            "span_minor": min(xd, yd),
            "pts": pts,
            "is_rect": True,
            "is_hollow": wt > 0 and ix > 0 and iy > 0,
        }

    if etype == "IFCCIRCLEPROFILEDEF" and len(parts) >= 4:
        r = (_parse_float(parts[3]) or 0.0) * l_scale
        if r <= 0:
            return None
        pts = _xform_2d([(r * math.cos(2.0 * math.pi * i / 16), r * math.sin(2.0 * math.pi * i / 16)) for i in range(16)])
        return {
            "area": math.pi * r * r,
            "outer_perim": 2.0 * math.pi * r,
            "span_major": 2.0 * r,
            "span_minor": 2.0 * r,
            "pts": pts,
            "is_rect": False,
            "is_hollow": False,
        }

    if etype == "IFCCIRCLEHOLLOWPROFILEDEF" and len(parts) >= 5:
        r = (_parse_float(parts[3]) or 0.0) * l_scale
        wt = (_parse_float(parts[4]) or 0.0) * l_scale
        if r <= 0:
            return None
        r_in = max(0.0, r - wt)
        pts = _xform_2d([(r * math.cos(2.0 * math.pi * i / 16), r * math.sin(2.0 * math.pi * i / 16)) for i in range(16)])
        return {
            "area": max(0.0, math.pi * (r * r - r_in * r_in)),
            "outer_perim": 2.0 * math.pi * r,
            "span_major": 2.0 * r,
            "span_minor": 2.0 * r,
            "pts": pts,
            "is_rect": False,
            "is_hollow": wt > 0 and r_in > 0,
        }

    if etype == "IFCISHAPEPROFILEDEF" and len(parts) >= 7:
        ow = (_parse_float(parts[3]) or 0.0) * l_scale
        od = (_parse_float(parts[4]) or 0.0) * l_scale
        tw = (_parse_float(parts[5]) or 0.0) * l_scale
        tf = (_parse_float(parts[6]) or 0.0) * l_scale
        if ow <= 0 or od <= 0:
            return None
        area = 2.0 * ow * tf + max(0.0, od - 2.0 * tf) * tw
        perim = 2.0 * ow + 2.0 * od + 2.0 * max(0.0, ow - tw)
        hx, hy = ow * 0.5, od * 0.5
        pts = _xform_2d([(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)])
        return {
            "area": area,
            "outer_perim": perim,
            "span_major": max(ow, od),
            "span_minor": min(ow, od),
            "pts": pts,
            "is_rect": False,
            "is_hollow": False,
        }

    if etype in ("IFCARBITRARYCLOSEDPROFILEDEF", "IFCARBITRARYPROFILEDEFWITHVOIDS") and len(parts) >= 3:
        outer_refs = _parse_refs(parts[2])
        if not outer_refs:
            return None
        outer_pts = _parse_curve_2d(outer_refs[0], entities, l_scale)
        if len(outer_pts) < 3:
            return None
        if math.hypot(outer_pts[0][0] - outer_pts[-1][0], outer_pts[0][1] - outer_pts[-1][1]) < 1e-7 and len(outer_pts) > 3:
            outer_pts = outer_pts[:-1]
        area, perim = _polygon_2d_area_perim(outer_pts)
        is_hollow = False
        if etype == "IFCARBITRARYPROFILEDEFWITHVOIDS" and len(parts) >= 4:
            for vref in _parse_refs(parts[3]):
                vpts = _parse_curve_2d(vref, entities, l_scale)
                if len(vpts) >= 3:
                    varea, _ = _polygon_2d_area_perim(vpts)
                    if varea > 0:
                        area = max(0.0, area - varea)
                        is_hollow = True
        if area <= 1e-9:
            return None
        xs = [p[0] for p in outer_pts]
        ys = [p[1] for p in outer_pts]
        dx = max(xs) - min(xs)
        dy = max(ys) - min(ys)
        return {
            "area": area,
            "outer_perim": perim,
            "span_major": max(dx, dy),
            "span_minor": min(dx, dy),
            "pts": outer_pts,
            "is_rect": False,
            "is_hollow": is_hollow,
        }

    return None


def _jacobi_3x3_eig(cov: list[list[float]]) -> tuple[list[float], list[tuple[float, float, float]]]:
    """Pure-Python 3x3 symmetric eigensolver returning (eigenvalues_desc, unit_eigenvectors_desc)."""
    a = [[cov[0][0], cov[0][1], cov[0][2]], [cov[1][0], cov[1][1], cov[1][2]], [cov[2][0], cov[2][1], cov[2][2]]]
    v = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    for _ in range(25):
        # Find largest off-diagonal element
        p, q = 0, 1
        max_off = abs(a[0][1])
        if abs(a[0][2]) > max_off:
            p, q, max_off = 0, 2, abs(a[0][2])
        if abs(a[1][2]) > max_off:
            p, q, max_off = 1, 2, abs(a[1][2])
        if max_off < 1e-13:
            break
        diff = a[q][q] - a[p][p]
        if abs(diff) < 1e-15:
            theta = math.pi * 0.25
        else:
            theta = 0.5 * math.atan2(2.0 * a[p][q], diff)
        c, s = math.cos(theta), math.sin(theta)
        app, aqq, apq = a[p][p], a[q][q], a[p][q]
        a[p][p] = c * c * app - 2.0 * s * c * apq + s * s * aqq
        a[q][q] = s * s * app + 2.0 * s * c * apq + c * c * aqq
        a[p][q] = a[q][p] = 0.0
        for r in range(3):
            if r != p and r != q:
                arp, arq = a[r][p], a[r][q]
                a[r][p] = a[p][r] = c * arp - s * arq
                a[r][q] = a[q][r] = s * arp + c * arq
            vrp, vrq = v[r][p], v[r][q]
            v[r][p] = c * vrp - s * vrq
            v[r][q] = s * vrp + c * vrq
    eigs = [(a[i][i], (v[0][i], v[1][i], v[2][i])) for i in range(3)]
    eigs.sort(key=lambda kv: kv[0], reverse=True)
    return [e[0] for e in eigs], [e[1] for e in eigs]


def _evaluate_mesh_pure(
    verts: list[tuple[float, float, float]],
    faces: list[tuple[int, int, int]],
    ifc_class: str,
) -> dict[str, Any] | None:
    """Pure-Python 3D triangulated mesh evaluator with parity to IFCAdapter._compute_mesh_quantities."""
    if not verts or not faces:
        return None

    xs = [p[0] for p in verts]
    ys = [p[1] for p in verts]
    zs = [p[2] for p in verts]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    min_z, max_z = min(zs), max(zs)
    dz = max(0.0, max_z - min_z)
    origin = verts[0]

    tri_areas: list[float] = []
    normals: list[tuple[float, float, float]] = []
    tri_centroids: list[tuple[float, float, float]] = []
    tri_faces_valid: list[tuple[int, int, int]] = []
    signed_vol_6 = 0.0
    total_surface = 0.0

    n_verts = len(verts)
    for i0, i1, i2 in faces:
        if not (0 <= i0 < n_verts and 0 <= i1 < n_verts and 0 <= i2 < n_verts):
            continue
        p0, p1, p2 = verts[i0], verts[i1], verts[i2]
        e1 = _vec3_sub(p1, p0)
        e2 = _vec3_sub(p2, p0)
        cr = _vec3_cross(e1, e2)
        cn = _vec3_norm(cr)
        if cn <= 1e-12:
            continue
        area = 0.5 * cn
        total_surface += area
        p0_rel = _vec3_sub(p0, origin)
        signed_vol_6 += _vec3_dot(p0_rel, cr)
        tri_areas.append(area)
        normals.append((cr[0] / cn, cr[1] / cn, cr[2] / cn))
        tri_centroids.append(((p0[0] + p1[0] + p2[0]) / 3.0, (p0[1] + p1[1] + p2[1]) / 3.0, (p0[2] + p1[2] + p2[2]) / 3.0))
        tri_faces_valid.append((i0, i1, i2))

    if not tri_areas:
        return None

    signed_vol = signed_vol_6 / 6.0
    net_volume = abs(signed_vol)
    if signed_vol < 0.0:
        normals = [(-n[0], -n[1], -n[2]) for n in normals]

    # Compute 3D PCA
    cx = sum(xs) / n_verts
    cy = sum(ys) / n_verts
    cz = sum(zs) / n_verts
    cxx = cxy = cxz = cyy = cyz = czz = 0.0
    for px, py, pz in verts:
        dx, dy, dz_v = px - cx, py - cy, pz - cz
        cxx += dx * dx
        cxy += dx * dy
        cxz += dx * dz_v
        cyy += dy * dy
        cyz += dy * dz_v
        czz += dz_v * dz_v
    inv_n = 1.0 / max(n_verts, 1)
    _, evecs3 = _jacobi_3x3_eig(
        [
            [cxx * inv_n, cxy * inv_n, cxz * inv_n],
            [cxy * inv_n, cyy * inv_n, cyz * inv_n],
            [cxz * inv_n, cyz * inv_n, czz * inv_n],
        ]
    )
    axis0, axis1, axis2 = evecs3[0], evecs3[1], evecs3[2]

    def _axis_span(ax: tuple[float, float, float]) -> float:
        projs = [(px - cx) * ax[0] + (py - cy) * ax[1] + (pz - cz) * ax[2] for px, py, pz in verts]
        return max(projs) - min(projs)

    spans3 = [_axis_span(axis0), _axis_span(axis1), _axis_span(axis2)]

    # 2D XY span via 2D PCA
    t_xy = math.atan2(2.0 * cxy, cxx - cyy) * 0.5
    ux2, uy2 = math.cos(t_xy), math.sin(t_xy)
    p2_a = [(px - cx) * ux2 + (py - cy) * uy2 for px, py, _ in verts]
    p2_b = [-(px - cx) * uy2 + (py - cy) * ux2 for px, py, _ in verts]
    s2_a = max(p2_a) - min(p2_a)
    s2_b = max(p2_b) - min(p2_b)
    span_major = max(s2_a, s2_b)
    span_minor = min(s2_a, s2_b)

    cls_low = ifc_class.lower()

    def _vert_smooth_side_area() -> tuple[float, float]:
        vert_idxs = [i for i, n in enumerate(normals) if abs(n[2]) <= 0.45]
        if not vert_idxs:
            return span_major * dz, span_minor
        v_area_tot = sum(tri_areas[i] for i in vert_idxs)
        est_side0 = 0.5 * v_area_tot
        est_thk = (net_volume / est_side0) if (net_volume > 1e-6 and est_side0 > 1e-6) else 0.0

        # Weld coincident vertices for adjacency
        weld_map: dict[tuple[int, int, int], int] = {}
        v_to_w: dict[int, int] = {}
        for ti in vert_idxs:
            for vi in tri_faces_valid[ti]:
                if vi not in v_to_w:
                    px, py, pz = verts[vi]
                    wk = (round(px * 10000), round(py * 10000), round(pz * 10000))
                    wid = weld_map.get(wk)
                    if wid is None:
                        wid = len(weld_map)
                        weld_map[wk] = wid
                    v_to_w[vi] = wid

        edge_to_tris: dict[tuple[int, int], list[int]] = {}
        for local_idx, ti in enumerate(vert_idxs):
            i0, i1, i2 = tri_faces_valid[ti]
            w0, w1, w2 = v_to_w[i0], v_to_w[i1], v_to_w[i2]
            for a_w, b_w in ((w0, w1), (w1, w2), (w2, w0)):
                if a_w == b_w:
                    continue
                ek = (a_w, b_w) if a_w < b_w else (b_w, a_w)
                edge_to_tris.setdefault(ek, []).append(local_idx)

        parent = list(range(len(vert_idxs)))

        def _find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for tlist in edge_to_tris.values():
            if len(tlist) < 2:
                continue
            first = tlist[0]
            n_first = normals[vert_idxs[first]]
            for other in tlist[1:]:
                if _vec3_dot(n_first, normals[vert_idxs[other]]) > 0.75:
                    ra, rb = _find(first), _find(other)
                    if ra != rb:
                        parent[rb] = ra

        patches: dict[int, list[int]] = {}
        for local_idx in range(len(vert_idxs)):
            patches.setdefault(_find(local_idx), []).append(vert_idxs[local_idx])

        patch_stats: list[tuple[float, float, tuple[float, float, float]]] = []
        for tlist in patches.values():
            pa = sum(tri_areas[ti] for ti in tlist)
            z_vals = [verts[vi][2] for ti in tlist for vi in tri_faces_valid[ti]]
            z_span = max(z_vals) - min(z_vals) if z_vals else dz
            pw = pa / max(z_span, 1e-4)
            nx = sum(tri_areas[ti] * normals[ti][0] for ti in tlist)
            ny = sum(tri_areas[ti] * normals[ti][1] for ti in tlist)
            nz = sum(tri_areas[ti] * normals[ti][2] for ti in tlist)
            pn = _vec3_unit((nx, ny, nz), (1.0, 0.0, 0.0))
            patch_stats.append((pa, pw, pn))

        large_normals = [pn for _, pw, pn in patch_stats if est_thk > 1e-4 and pw > est_thk * 2.0]
        if est_thk > 1e-4:
            p1_area = sum(pa for pa, pw, _ in patch_stats if pw > est_thk * 1.35)
            if p1_area > 1e-6 and net_volume > 1e-6:
                est_thk = net_volume / (0.5 * p1_area)
                large_normals = [pn for _, pw, pn in patch_stats if pw > est_thk * 2.0]

        side_area = 0.0
        for pa, pw, pn in patch_stats:
            if est_thk > 1e-4:
                if pw <= est_thk * 1.25:
                    continue
                if pw <= est_thk * 1.68 and large_normals and not any(abs(_vec3_dot(pn, ln)) > 0.96 for ln in large_normals):
                    continue
            side_area += pa

        if side_area <= 1e-6:
            side_area = v_area_tot
        net_a = 0.5 * side_area
        thk = (net_volume / net_a) if (net_volume > 1e-6 and net_a > 1e-6) else span_minor
        return net_a, thk

    if any(k in cls_low for k in ("slab", "roof", "footing", "ramp", "landing", "pavement", "course", "surfacefeature", "kerb")):
        up_area = sum(a for a, n in zip(tri_areas, normals, strict=True) if n[2] > 0.45)
        down_area = sum(a for a, n in zip(tri_areas, normals, strict=True) if n[2] < -0.45)
        net_area = max(up_area, down_area) if max(up_area, down_area) > 1e-6 else total_surface * 0.5
        length_m = spans3[0] if "kerb" in cls_low else span_major
        thickness_m = dz
        height_m = dz
    elif any(k in cls_low for k in ("plate", "covering", "sign", "shadingdevice")):
        horiz_area = sum(a for a, n in zip(tri_areas, normals, strict=True) if abs(n[2]) > 0.45)
        vert_area = sum(a for a, n in zip(tri_areas, normals, strict=True) if abs(n[2]) <= 0.45)
        if "sign" in cls_low:
            # Dominant face orientation side area
            best_orient = 0.0
            for n_ref in normals:
                aligned = sum(a for a, n in zip(tri_areas, normals, strict=True) if abs(_vec3_dot(n, n_ref)) > 0.72)
                best_orient = max(best_orient, aligned)
            net_area = 0.5 * best_orient if best_orient > 1e-6 else 0.5 * total_surface
            length_m = spans3[0]
            thickness_m = spans3[2]
            height_m = dz
        elif vert_area > horiz_area:
            net_area, thk_est = _vert_smooth_side_area()
            length_m = (net_area / dz) if (dz > 1e-4 and span_minor > thk_est * 1.8) else span_major
            thickness_m = thk_est if (0 < thk_est <= span_minor * 1.05) else span_minor
            height_m = dz
        else:
            up_area = sum(a for a, n in zip(tri_areas, normals, strict=True) if n[2] > 0.45)
            down_area = sum(a for a, n in zip(tri_areas, normals, strict=True) if n[2] < -0.45)
            net_area = max(up_area, down_area) if max(up_area, down_area) > 1e-6 else total_surface * 0.5
            length_m = span_major
            thickness_m = dz
            height_m = dz
    elif any(k in cls_low for k in ("wall", "curtainwall")):
        net_area, thk_est = _vert_smooth_side_area()
        is_non_straight = dz > 1e-4 and thk_est > 1e-4 and span_minor > thk_est * 1.8
        length_m = (net_area / dz) if is_non_straight else span_major
        thickness_m = thk_est if (is_non_straight or (0 < thk_est <= span_minor * 1.05)) else span_minor
        height_m = dz
    elif any(k in cls_low for k in ("door", "window")):
        vert_idxs = [i for i, n in enumerate(normals) if abs(n[2]) < 0.5 and math.hypot(n[0], n[1]) > 0.7]
        if vert_idxs:
            wx = wy = 0.0
            for i in vert_idxs:
                hm = math.hypot(normals[i][0], normals[i][1])
                a2 = 2.0 * math.atan2(normals[i][1] / hm, normals[i][0] / hm)
                wx += tri_areas[i] * math.cos(a2)
                wy += tri_areas[i] * math.sin(a2)
            dom_t = 0.5 * math.atan2(wy, wx)
            dnx, dny = math.cos(dom_t), math.sin(dom_t)
            main_a = sum(
                tri_areas[i]
                for i in vert_idxs
                if abs((normals[i][0] * dnx + normals[i][1] * dny) / math.hypot(normals[i][0], normals[i][1])) > 0.72
            )
            net_area = 0.5 * main_a if main_a > 1e-6 else 0.5 * sum(tri_areas[i] for i in vert_idxs)
        else:
            net_area = span_major * dz
        length_m = span_major
        thickness_m = span_minor
        height_m = dz
    elif any(k in cls_low for k in ("column", "pile")):
        length_m = dz if abs(axis0[2]) >= 0.90 else spans3[0]
        thickness_m = span_major
        height_m = dz
        net_area = total_surface
    elif any(
        k in cls_low
        for k in ("pipe", "duct", "flowsegment", "flowfitting", "distributionflow", "conduit", "cable", "beam", "member", "railing", "rail", "track")
    ):
        length_m = spans3[0]
        thickness_m = spans3[1]
        height_m = spans3[2]
        if any(k in cls_low for k in ("pipe", "duct", "flowsegment", "conduit")):
            lat_idxs = [i for i, n in enumerate(normals) if abs(_vec3_dot(n, axis0)) <= 0.85]
            if lat_idxs:
                out_a = 0.0
                in_a = 0.0
                in_nx = in_ny = in_nz = 0.0
                for i in lat_idxs:
                    rc = (tri_centroids[i][0] - cx, tri_centroids[i][1] - cy, tri_centroids[i][2] - cz)
                    proj_ax = _vec3_dot(rc, axis0)
                    rad_v = (rc[0] - proj_ax * axis0[0], rc[1] - proj_ax * axis0[1], rc[2] - proj_ax * axis0[2])
                    rd = _vec3_dot(rad_v, normals[i])
                    if rd >= -1e-6:
                        out_a += tri_areas[i]
                    else:
                        in_a += tri_areas[i]
                        in_nx += tri_areas[i] * normals[i][0]
                        in_ny += tri_areas[i] * normals[i][1]
                        in_nz += tri_areas[i] * normals[i][2]
                if in_a > 1e-6 and (_vec3_norm((in_nx, in_ny, in_nz)) / in_a) < 0.40:
                    net_area = out_a
                else:
                    net_area = out_a + in_a
            else:
                net_area = total_surface
        else:
            net_area = total_surface
    else:
        length_m = span_major
        thickness_m = span_minor
        height_m = dz
        net_area = total_surface

    return {
        "volume": round(net_volume, 5),
        "net_area": round(net_area, 5),
        "surface_area": round(total_surface, 5),
        "length": round(length_m, 4),
        "thickness": round(thickness_m, 4),
        "height": round(height_m, 4),
        "bbox": [round(min_x, 4), round(min_y, 4), round(min_z, 4), round(max_x, 4), round(max_y, 4), round(max_z, 4)],
        "footprint_pts": [
            (round(min_x, 3), round(min_y, 3)),
            (round(max_x, 3), round(min_y, 3)),
            (round(max_x, 3), round(max_y, 3)),
            (round(min_x, 3), round(max_y, 3)),
        ],
    }


def _evaluate_rep_item(
    item_id: int,
    entities: dict[int, tuple[str, str]],
    l_scale: float,
    ifc_class: str,
    world_rot: Any,
    world_orig: tuple[float, float, float],
    depth_guard: int = 0,
) -> dict[str, Any] | None:
    """Evaluates a single IFC 3D shape representation item in pure Python."""
    if depth_guard > 8 or item_id not in entities:
        return None
    etype, args_raw = entities[item_id]
    parts = _split_top_level(args_raw)

    if etype == "IFCMAPPEDITEM" and len(parts) >= 2:
        src_refs = _parse_refs(parts[0])
        tgt_refs = _parse_refs(parts[1])
        if not src_refs or src_refs[0] not in entities:
            return None
        ms_ent = entities[src_refs[0]]
        if ms_ent[0] != "IFCREPRESENTATIONMAP":
            return None
        ms_parts = _split_top_level(ms_ent[1])
        mrep_refs = _parse_refs(ms_parts[1]) if len(ms_parts) > 1 else []
        if not mrep_refs or mrep_refs[0] not in entities:
            return None
        scale_f = 1.0
        if tgt_refs and tgt_refs[0] in entities and "CARTESIANTRANSFORMATIONOPERATOR" in entities[tgt_refs[0]][0]:
            tparts = _split_top_level(entities[tgt_refs[0]][1])
            sv = _parse_float(tparts[3]) if len(tparts) > 3 else None
            if sv is not None and sv > 0:
                scale_f = sv
        mrep_parts = _split_top_level(entities[mrep_refs[0]][1])
        sub_refs = _parse_refs(mrep_parts[3]) if len(mrep_parts) > 3 else []
        return _evaluate_rep_items_combined(sub_refs, entities, l_scale * scale_f, ifc_class, world_rot, world_orig, depth_guard + 1)

    if etype in ("IFCBOOLEANCLIPPINGRESULT", "IFCBOOLEANRESULT") and len(parts) >= 3:
        op = parts[0].strip(".").upper()
        op1_refs = _parse_refs(parts[1])
        op2_refs = _parse_refs(parts[2])
        g1 = _evaluate_rep_item(op1_refs[0], entities, l_scale, ifc_class, world_rot, world_orig, depth_guard + 1) if op1_refs else None
        if g1 is None:
            return None
        if op == "DIFFERENCE" and op2_refs and op2_refs[0] in entities and entities[op2_refs[0]][0] != "IFCHALFSPACESOLID":
            g2 = _evaluate_rep_item(op2_refs[0], entities, l_scale, ifc_class, world_rot, world_orig, depth_guard + 1)
            if g2 is not None and g2["volume"] > 0:
                g1 = dict(g1)
                g1["volume"] = round(max(0.0, g1["volume"] - min(g1["volume"], g2["volume"])), 5)
        return g1

    if etype == "IFCEXTRUDEDAREASOLID" and len(parts) >= 4:
        prof_refs = _parse_refs(parts[0])
        pos_refs = _parse_refs(parts[1])
        dir_refs = _parse_refs(parts[2])
        depth = (_parse_float(parts[3]) or 0.0) * l_scale
        if not prof_refs or depth <= 1e-9:
            return None
        prof = _evaluate_profile_2d(prof_refs[0], entities, l_scale)
        if prof is None:
            return None

        loc_rot, loc_orig = _parse_axis2_placement(pos_refs[0], entities, l_scale) if pos_refs else (_IDENT_MAT3, _ZERO_VEC3)
        ext_dir_local = _parse_direction(dir_refs[0], entities, (0.0, 0.0, 1.0)) if dir_refs else (0.0, 0.0, 1.0)
        comb_rot = _mat3_mul(world_rot, loc_rot)
        comb_orig = _vec3_add(world_orig, _mat3_mul_vec(world_rot, loc_orig))
        world_ext_dir = _vec3_unit(_mat3_mul_vec(comb_rot, ext_dir_local), (0.0, 0.0, 1.0))

        eff_depth = depth * max(abs(ext_dir_local[2]), 1e-6)
        vol = prof["area"] * eff_depth
        outer_lat_area = prof["outer_perim"] * depth
        total_surf = outer_lat_area + 2.0 * prof["area"]

        # Transform profile 2D corners at base & top to world 3D for accurate bbox & orientation
        pts3_world: list[tuple[float, float, float]] = []
        for px, py in prof["pts"]:
            base_w = _vec3_add(comb_orig, _mat3_mul_vec(comb_rot, (px, py, 0.0)))
            top_w = _vec3_add(base_w, (world_ext_dir[0] * depth, world_ext_dir[1] * depth, world_ext_dir[2] * depth))
            pts3_world.append(base_w)
            pts3_world.append(top_w)

        xs = [p[0] for p in pts3_world]
        ys = [p[1] for p in pts3_world]
        zs = [p[2] for p in pts3_world]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        min_z, max_z = min(zs), max(zs)
        dz = max(0.0, max_z - min_z)
        is_vert_extrude = abs(world_ext_dir[2]) > 0.70

        cls_low = ifc_class.lower()
        smaj = prof["span_major"]
        smin = prof["span_minor"]

        if any(k in cls_low for k in ("pipe", "duct", "flowsegment", "flowfitting", "distributionflow", "conduit", "cable", "beam", "member", "railing", "rail", "track")):
            is_mep_flow = any(k in cls_low for k in ("pipe", "duct", "flowsegment", "conduit"))
            if not is_mep_flow and is_vert_extrude and smaj > depth * 1.25:
                length_m = smaj
                thickness_m = smin
                height_m = depth
            else:
                length_m = depth
                thickness_m = smaj
                height_m = smin
            net_area = outer_lat_area if is_mep_flow else total_surf
        elif any(k in cls_low for k in ("column", "pile")):
            length_m = depth if is_vert_extrude else max(dz, depth)
            thickness_m = smaj
            height_m = dz if dz > 1e-6 else depth
            net_area = total_surf
        elif any(k in cls_low for k in ("slab", "roof", "footing", "ramp", "landing", "pavement", "course", "surfacefeature", "kerb")):
            if is_vert_extrude:
                net_area = prof["area"]
                length_m = smaj
                thickness_m = depth
                height_m = depth
            else:
                # Horizontally extruded kerb or sloped slab
                net_area = smaj * depth if smaj > 0 else prof["area"]
                length_m = depth
                thickness_m = dz
                height_m = dz
        elif any(k in cls_low for k in ("wall", "curtainwall", "plate", "covering", "sign", "shadingdevice", "door", "window")):
            if is_vert_extrude:
                # Vertically extruded: profile is plan footprint (e.g. L-wall, curved wall, straight wall, vertical plate, or horizontal plate)
                if any(k in cls_low for k in ("plate", "covering")) and prof["area"] > 0.5 * outer_lat_area:
                    # Horizontal plate/covering extruded vertically by thin thickness
                    net_area = prof["area"]
                    length_m = smaj
                    thickness_m = depth
                    height_m = depth
                elif prof["is_rect"]:
                    length_m = smaj
                    thickness_m = smin
                    height_m = depth
                    net_area = smaj * depth
                else:
                    # General closed plan wall profile (L-wall, U-wall, curved wall): solve 2*t^2 - P*t + 2*A = 0
                    perim = prof["outer_perim"]
                    p_area = prof["area"]
                    disc = perim * perim - 16.0 * p_area
                    if disc >= 0.0 and perim > 1e-6:
                        thk = (perim - math.sqrt(disc)) * 0.25
                        cl_len = p_area / max(thk, 1e-6)
                        thickness_m = thk
                        length_m = cl_len
                        height_m = depth
                        net_area = cl_len * depth
                    else:
                        length_m = smaj
                        thickness_m = smin
                        height_m = depth
                        net_area = 0.5 * outer_lat_area
            else:
                # Horizontally extruded panel/plate/wall through its thickness (e.g. vertical plate depth=0.024)
                net_area = prof["area"]
                thickness_m = depth
                height_m = dz if dz > 1e-6 else smin
                length_m = (prof["area"] / height_m) if height_m > 1e-6 else smaj
        else:
            length_m = max(smaj, depth)
            thickness_m = min(smaj, smin)
            height_m = dz if dz > 1e-6 else depth
            net_area = total_surf

        return {
            "volume": round(vol, 5),
            "net_area": round(net_area, 5),
            "surface_area": round(total_surf, 5),
            "length": round(length_m, 4),
            "thickness": round(thickness_m, 4),
            "height": round(height_m, 4),
            "bbox": [round(min_x, 4), round(min_y, 4), round(min_z, 4), round(max_x, 4), round(max_y, 4), round(max_z, 4)],
            "footprint_pts": [
                (round(min_x, 3), round(min_y, 3)),
                (round(max_x, 3), round(min_y, 3)),
                (round(max_x, 3), round(max_y, 3)),
                (round(min_x, 3), round(max_y, 3)),
            ],
            "is_vert_extrude": is_vert_extrude,
            "extrude_depth": depth,
            "profile_area": prof["area"],
        }

    if etype == "IFCSWEPTDISKSOLID" and len(parts) >= 2:
        dir_refs = _parse_refs(parts[0])
        r_out = (_parse_float(parts[1]) or 0.0) * l_scale
        r_in = (_parse_float(parts[2]) or 0.0) * l_scale if len(parts) > 2 else 0.0
        if not dir_refs or r_out <= 0:
            return None
        d_len = _curve_length_3d(dir_refs[0], entities, l_scale)
        if d_len <= 1e-9:
            return None
        vol = math.pi * max(0.0, r_out * r_out - r_in * r_in) * d_len
        outer_area = 2.0 * math.pi * r_out * d_len
        return {
            "volume": round(vol, 5),
            "net_area": round(outer_area, 5),
            "surface_area": round(outer_area + 2.0 * math.pi * r_in * d_len, 5),
            "length": round(d_len, 4),
            "thickness": round(2.0 * r_out, 4),
            "height": round(2.0 * r_out, 4),
            "bbox": [0.0] * 6,
            "footprint_pts": [],
        }

    if etype == "IFCTRIANGULATEDFACESET" and len(parts) >= 4:
        coord_refs = _parse_refs(parts[0])
        if not coord_refs:
            return None
        pts_local = _parse_point_list_3d(coord_refs[0], entities, l_scale)
        if not pts_local:
            return None
        pts_world = [_vec3_add(world_orig, _mat3_mul_vec(world_rot, p)) for p in pts_local]
        idx_nums = [int(x) for x in _INT_RE.findall(parts[3])]
        pn_idx: list[int] = []
        if len(parts) > 4 and parts[4].strip() not in ("$", ""):
            pn_idx = [int(x) for x in _INT_RE.findall(parts[4])]

        faces: list[tuple[int, int, int]] = []
        for i in range(0, len(idx_nums) - 2, 3):
            a_i, b_i, c_i = idx_nums[i] - 1, idx_nums[i + 1] - 1, idx_nums[i + 2] - 1
            if pn_idx:
                if 0 <= a_i < len(pn_idx) and 0 <= b_i < len(pn_idx) and 0 <= c_i < len(pn_idx):
                    a_i, b_i, c_i = pn_idx[a_i] - 1, pn_idx[b_i] - 1, pn_idx[c_i] - 1
                else:
                    continue
            faces.append((a_i, b_i, c_i))
        return _evaluate_mesh_pure(pts_world, faces, ifc_class)

    return None


def _extract_tfs_mesh(
    item_id: int,
    entities: dict[int, tuple[str, str]],
    l_scale: float,
    world_rot: Any,
    world_orig: tuple[float, float, float],
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]] | None:
    ent = entities.get(item_id)
    if not ent or ent[0] != "IFCTRIANGULATEDFACESET":
        return None
    parts = _split_top_level(ent[1])
    if len(parts) < 4:
        return None
    coord_refs = _parse_refs(parts[0])
    if not coord_refs:
        return None
    pts_local = _parse_point_list_3d(coord_refs[0], entities, l_scale)
    if not pts_local:
        return None
    pts_world = [_vec3_add(world_orig, _mat3_mul_vec(world_rot, p)) for p in pts_local]
    idx_nums = [int(x) for x in _INT_RE.findall(parts[3])]
    pn_idx: list[int] = []
    if len(parts) > 4 and parts[4].strip() not in ("$", ""):
        pn_idx = [int(x) for x in _INT_RE.findall(parts[4])]

    faces: list[tuple[int, int, int]] = []
    for i in range(0, len(idx_nums) - 2, 3):
        a_i, b_i, c_i = idx_nums[i] - 1, idx_nums[i + 1] - 1, idx_nums[i + 2] - 1
        if pn_idx:
            if 0 <= a_i < len(pn_idx) and 0 <= b_i < len(pn_idx) and 0 <= c_i < len(pn_idx):
                a_i, b_i, c_i = pn_idx[a_i] - 1, pn_idx[b_i] - 1, pn_idx[c_i] - 1
            else:
                continue
        faces.append((a_i, b_i, c_i))
    return (pts_world, faces) if faces else None


def _evaluate_rep_items_combined(
    item_ids: list[int],
    entities: dict[int, tuple[str, str]],
    l_scale: float,
    ifc_class: str,
    world_rot: Any,
    world_orig: tuple[float, float, float],
    depth_guard: int = 0,
) -> dict[str, Any] | None:
    # Merge multiple IFCTRIANGULATEDFACESET items (e.g., outer shell + inner hollow bore/flue) into one mesh
    tfs_verts: list[tuple[float, float, float]] = []
    tfs_faces: list[tuple[int, int, int]] = []
    other_ids: list[int] = []
    for iid in item_ids:
        ent = entities.get(iid)
        if ent and ent[0] == "IFCTRIANGULATEDFACESET":
            mesh = _extract_tfs_mesh(iid, entities, l_scale, world_rot, world_orig)
            if mesh is not None:
                v_off = len(tfs_verts)
                tfs_verts.extend(mesh[0])
                tfs_faces.extend((a + v_off, b + v_off, c + v_off) for a, b, c in mesh[1])
        else:
            other_ids.append(iid)

    results = []
    if tfs_verts and tfs_faces:
        mres = _evaluate_mesh_pure(tfs_verts, tfs_faces, ifc_class)
        if mres is not None:
            results.append(mres)
    for iid in other_ids:
        res = _evaluate_rep_item(iid, entities, l_scale, ifc_class, world_rot, world_orig, depth_guard)
        if res is not None:
            results.append(res)
    if not results:
        return None
    if len(results) == 1:
        return results[0]

    bboxes = [r["bbox"] for r in results if any(v != 0.0 for v in r["bbox"])]
    if bboxes:
        bbox = [
            round(min(b[0] for b in bboxes), 4),
            round(min(b[1] for b in bboxes), 4),
            round(min(b[2] for b in bboxes), 4),
            round(max(b[3] for b in bboxes), 4),
            round(max(b[4] for b in bboxes), 4),
            round(max(b[5] for b in bboxes), 4),
        ]
    else:
        bbox = [0.0] * 6
    return {
        "volume": round(sum(r["volume"] for r in results), 5),
        "net_area": round(sum(r["net_area"] for r in results), 5),
        "surface_area": round(sum(r["surface_area"] for r in results), 5),
        "length": round(max(r["length"] for r in results), 4),
        "thickness": round(max(r["thickness"] for r in results), 4),
        "height": round(max(r["height"] for r in results), 4),
        "bbox": bbox,
        "footprint_pts": [
            (round(bbox[0], 3), round(bbox[1], 3)),
            (round(bbox[3], 3), round(bbox[1], 3)),
            (round(bbox[3], 3), round(bbox[4], 3)),
            (round(bbox[0], 3), round(bbox[4], 3)),
        ]
        if bboxes
        else [],
    }


def _evaluate_product_geometry(
    prod_parts: list[str],
    entities: dict[int, tuple[str, str]],
    l_scale: float,
    ifc_class: str,
    placement_cache: dict[int, tuple[Any, tuple[float, float, float]]],
) -> dict[str, Any] | None:
    if len(prod_parts) <= 6:
        return None
    rep_refs = _parse_refs(prod_parts[6])
    if not rep_refs or rep_refs[0] not in entities:
        return None
    pds = entities[rep_refs[0]]
    if pds[0] != "IFCPRODUCTDEFINITIONSHAPE":
        return None
    pds_parts = _split_top_level(pds[1])
    shape_rep_refs = _parse_refs(pds_parts[2]) if len(pds_parts) > 2 else []
    if not shape_rep_refs:
        return None

    place_refs = _parse_refs(prod_parts[5]) if len(prod_parts) > 5 else []
    world_rot, world_orig = (
        _resolve_placement_xform(place_refs[0], entities, l_scale, placement_cache)
        if place_refs
        else (_IDENT_MAT3, _ZERO_VEC3)
    )

    body_items: list[int] = []
    fallback_items: list[int] = []
    axis_length = 0.0
    for sr_id in shape_rep_refs:
        srent = entities.get(sr_id)
        if not srent or srent[0] != "IFCSHAPEREPRESENTATION":
            continue
        sr_parts = _split_top_level(srent[1])
        rep_ident = _decode_step_str(sr_parts[1]).strip().lower() if len(sr_parts) > 1 and sr_parts[1] != "$" else ""
        rep_type = _decode_step_str(sr_parts[2]).strip().lower() if len(sr_parts) > 2 and sr_parts[2] != "$" else ""
        item_refs = _parse_refs(sr_parts[3]) if len(sr_parts) > 3 else []
        if rep_ident == "axis":
            for ir in item_refs:
                axis_length = max(axis_length, _curve_length_3d(ir, entities, l_scale))
            continue
        if rep_ident in ("body", "") or rep_type in ("sweptsolid", "brep", "tessellation", "csg", "clipping", "mappedrepresentation"):
            body_items.extend(item_refs)
        elif rep_ident not in ("footprint", "box", "annotation", "plan"):
            fallback_items.extend(item_refs)

    target_items = body_items or fallback_items
    gdata = (
        _evaluate_rep_items_combined(target_items, entities, l_scale, ifc_class, world_rot, world_orig)
        if target_items
        else None
    )
    if (
        gdata is not None
        and axis_length > 1e-4
        and gdata["length"] <= 1e-5
        and any(k in ifc_class.lower() for k in ("pipe", "duct", "flowsegment", "beam", "member", "wall"))
    ):
        gdata["length"] = round(axis_length, 4)
    return gdata


def parse_ifc_step_file_full(
    spath: Path,
) -> tuple[str, dict[str, float | None], list[dict[str, Any]], dict[str, Any]]:
    """Full pure-Python STEP IFC parser returning (schema, storeys_dict, raw_element_dicts, step_meta)."""
    raw_bytes = spath.read_bytes()
    if b"\x00" in raw_bytes:
        raise ValueError(f"Invalid IFC STEP file '{spath.name}': binary NUL byte detected.")
    raw_text = raw_bytes.decode("utf-8", errors="replace")
    schema, entities = _iter_step_statements(raw_text)
    units = _detect_unit_scales(entities)
    l_scale = units["length"]
    a_scale = units["area"]
    v_scale = units["volume"]
    m_scale_kg = units["mass_kg"]

    # 1. Spatial containers (Storeys + IFC4.3 BridgePart/RoadPart/FacilityPart/Site/etc.)
    spatial_by_id: dict[int, tuple[str, float | None]] = {}
    storeys_out: dict[str, float | None] = {}
    for eid, (etype, args_raw) in entities.items():
        if etype in _SPATIAL_CONTAINER_CLASSES:
            parts = _split_top_level(args_raw)
            name = _decode_step_str(parts[2]).strip() if len(parts) > 2 and parts[2] != "$" else ""
            long_name = _decode_step_str(parts[7]).strip() if len(parts) > 7 and parts[7] != "$" else ""
            sname = (name or long_name or f"{etype}_{eid}").strip()
            elev_m: float | None = None
            if etype == "IFCBUILDINGSTOREY" and len(parts) > 9:
                elev_raw = _parse_float(parts[9])
                if elev_raw is not None:
                    elev_m = round(elev_raw * l_scale, 4)
            spatial_by_id[eid] = (sname, elev_m)
            if etype not in _STOREY_REPORT_EXCLUDE:
                storeys_out[sname] = elev_m

    # 2. Spatial containment + IFCRELAGGREGATES hierarchy
    elem_to_storey: dict[int, tuple[str, float | None]] = {}
    for etype, args_raw in entities.values():
        if etype == "IFCRELCONTAINEDINSPATIALSTRUCTURE":
            parts = _split_top_level(args_raw)
            if len(parts) >= 6:
                rel_elems = _parse_refs(parts[4])
                struct_refs = _parse_refs(parts[5])
                if struct_refs and struct_refs[0] in spatial_by_id:
                    sinfo = spatial_by_id[struct_refs[0]]
                    for reid in rel_elems:
                        elem_to_storey[reid] = sinfo

    child_to_parent: dict[int, int] = {}
    parent_to_children: dict[int, list[int]] = {}
    for etype, args_raw in entities.values():
        if etype == "IFCRELAGGREGATES":
            parts = _split_top_level(args_raw)
            if len(parts) >= 6:
                p_refs = _parse_refs(parts[4])
                c_refs = _parse_refs(parts[5])
                if p_refs:
                    pid = p_refs[0]
                    for cid in c_refs:
                        child_to_parent[cid] = pid
                        parent_to_children.setdefault(pid, []).append(cid)

    def _resolve_storey(eid: int) -> tuple[str, float | None]:
        cur: int | None = eid
        visited: set[int] = set()
        while cur is not None and cur not in visited:
            visited.add(cur)
            if cur in elem_to_storey:
                return elem_to_storey[cur]
            if cur != eid and cur in spatial_by_id:
                return spatial_by_id[cur]
            cur = child_to_parent.get(cur)
        return "Unassigned_Spatial_Container", None

    # 3. Type names + type HasPropertySets (IfcTypeObject index 5)
    type_names: dict[int, str] = {}
    type_pset_refs: dict[int, list[int]] = {}
    for eid, (etype, args_raw) in entities.items():
        if (etype.endswith("TYPE") or etype.endswith("STYLE")) and etype.startswith("IFC"):
            parts = _split_top_level(args_raw)
            if len(parts) > 2 and parts[2] != "$":
                t = _decode_step_str(parts[2]).strip()
                if t:
                    type_names[eid] = t
            if len(parts) > 5 and parts[5] != "$":
                prefs = _parse_refs(parts[5])
                if prefs:
                    type_pset_refs[eid] = prefs

    elem_to_type: dict[int, str] = {}
    elem_to_type_id: dict[int, int] = {}
    for etype, args_raw in entities.values():
        if etype == "IFCRELDEFINESBYTYPE":
            parts = _split_top_level(args_raw)
            if len(parts) >= 6:
                rel_objs = _parse_refs(parts[4])
                trefs = _parse_refs(parts[5])
                if trefs:
                    tid = trefs[0]
                    tn = type_names.get(tid, "")
                    for oid in rel_objs:
                        if tn:
                            elem_to_type[oid] = tn
                        elem_to_type_id[oid] = tid

    # 4. Quantities (IFCELEMENTQUANTITY & numeric IFCPROPERTYSET) normalized deterministically to SI
    def _scale_qty_val(val: float, kind: str, unit_refs: list[int]) -> float:
        if unit_refs:
            utype, uscale = _resolve_named_unit_scale(unit_refs[0], entities)
            if uscale > 0:
                if kind == "mass_kg" or utype == "MASSUNIT":
                    return val * (uscale / 1000.0)
                return val * uscale
        if kind == "length":
            return val * l_scale
        if kind == "area":
            return val * a_scale
        if kind == "volume":
            return val * v_scale
        if kind == "mass_kg":
            return val * m_scale_kg
        return val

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
                urefs = _parse_refs(parts[2]) if len(parts) > 2 else []
                if qname and qval is not None and qval > 0:
                    kind = (
                        "length"
                        if etype == "IFCQUANTITYLENGTH"
                        else "area"
                        if etype == "IFCQUANTITYAREA"
                        else "volume"
                        if etype == "IFCQUANTITYVOLUME"
                        else "mass_kg"
                        if etype == "IFCQUANTITYWEIGHT"
                        else "count"
                    )
                    si_val = round(_scale_qty_val(qval, kind, urefs), 6)
                    qty_single[eid] = (qname, si_val, kind)
        elif etype == "IFCPROPERTYSINGLEVALUE":
            parts = _split_top_level(args_raw)
            if len(parts) >= 3:
                pname = _decode_step_str(parts[0]).strip()
                wrapper, pval = _parse_typed_float(parts[2])
                urefs = _parse_refs(parts[3]) if len(parts) > 3 else []
                if pname and pval is not None and pval > 0:
                    pl = pname.lower()
                    if "VOLUME" in wrapper or "volume" in pl:
                        kind = "volume"
                    elif "AREA" in wrapper or "area" in pl:
                        kind = "area"
                    elif "MASS" in wrapper or "weight" in pl or "mass" in pl:
                        kind = "mass_kg"
                    elif "LENGTH" in wrapper or any(w in pl for w in ("length", "width", "height", "depth", "thickness", "perimeter")):
                        kind = "length"
                    else:
                        kind = "count"
                    si_val = round(_scale_qty_val(pval, kind, urefs), 6)
                    qty_single[eid] = (pname, si_val, kind)

    def _collect_complex_qty(qid: int, out: dict[str, float], seen: set[int]) -> None:
        if qid in seen:
            return
        seen.add(qid)
        if qid in qty_single:
            qn, qv, _ = qty_single[qid]
            out[qn] = qv
            return
        ent = entities.get(qid)
        if ent and ent[0] == "IFCPHYSICALCOMPLEXQUANTITY":
            cparts = _split_top_level(ent[1])
            if len(cparts) >= 3:
                for sub_id in _parse_refs(cparts[2]):
                    _collect_complex_qty(sub_id, out, seen)

    qset_map: dict[int, tuple[bool, dict[str, float]]] = {}
    for eid, (etype, args_raw) in entities.items():
        if etype == "IFCELEMENTQUANTITY":
            parts = _split_top_level(args_raw)
            if len(parts) >= 6:
                qrefs = _parse_refs(parts[5])
                vals: dict[str, float] = {}
                for qr in qrefs:
                    _collect_complex_qty(qr, vals, set())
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
                            if any(
                                w in pl
                                for w in ("volume", "area", "length", "width", "height", "depth", "thickness", "perimeter", "weight", "mass")
                            ):
                                vals[pn] = pv
                    if vals:
                        is_qto = "qto_" in pset_name or "basequantities" in pset_name
                        qset_map[eid] = (is_qto, vals)

    elem_qtos: dict[int, dict[str, float]] = {}
    elem_has_qto: dict[int, bool] = {}

    # Inherit type-level HasPropertySets FIRST so instance-level properties override them
    for oid, tid in elem_to_type_id.items():
        for pr in type_pset_refs.get(tid, ()):
            if pr in qset_map:
                is_qto, qvals = qset_map[pr]
                elem_qtos.setdefault(oid, {}).update(qvals)
                if is_qto:
                    elem_has_qto[oid] = True

    for etype, args_raw in entities.values():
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

    # 5. Voiding openings (IFCRELVOIDSELEMENT)
    host_to_openings: dict[int, list[int]] = {}
    for etype, args_raw in entities.values():
        if etype == "IFCRELVOIDSELEMENT":
            parts = _split_top_level(args_raw)
            if len(parts) >= 6:
                host_refs = _parse_refs(parts[4])
                op_refs = _parse_refs(parts[5])
                if host_refs and op_refs:
                    host_to_openings.setdefault(host_refs[0], []).append(op_refs[0])

    placement_cache: dict[int, tuple[Any, tuple[float, float, float]]] = {}

    def _pick_si_qty(qlow: dict[str, float], keys: tuple[str, ...]) -> float:
        for k in keys:
            if k in qlow and qlow[k] > 0:
                return round(float(qlow[k]), 5)
        return 0.0

    # 6. Extract IfcSpace rooms (for DrawingIntelligence.rooms without emitting into takeoff elements)
    rooms_out: list[dict[str, Any]] = []
    for eid, (etype, args_raw) in entities.items():
        if etype != "IFCSPACE":
            continue
        parts = _split_top_level(args_raw)
        gid = _decode_step_str(parts[0]).strip() if len(parts) > 0 and parts[0] != "$" else f"SPACE_{eid}"
        raw_name = _decode_step_str(parts[2]).strip() if len(parts) > 2 and parts[2] != "$" else ""
        long_name = _decode_step_str(parts[7]).strip() if len(parts) > 7 and parts[7] != "$" else ""
        rname = (long_name or raw_name or f"Space_{eid}").strip()
        storey_name, _ = _resolve_storey(eid)
        qvals = elem_qtos.get(eid, {})
        qlow = {k.lower(): v for k, v in qvals.items()}
        area_m2 = _pick_si_qty(qlow, ("netfloorarea", "grossfloorarea", "netarea", "grossarea", "area"))
        perim_m = _pick_si_qty(qlow, ("netperimeter", "grossperimeter", "perimeter"))
        gspace = _evaluate_product_geometry(parts, entities, l_scale, "IfcSlab", placement_cache)
        bbox2 = [0.0, 0.0, 0.0, 0.0]
        centroid = [0.0, 0.0]
        if gspace is not None:
            if area_m2 <= 0:
                area_m2 = round(float(gspace["net_area"]), 4)
            b3 = gspace["bbox"]
            bbox2 = [b3[0], b3[1], b3[3], b3[4]]
            centroid = [round(0.5 * (b3[0] + b3[3]), 4), round(0.5 * (b3[1] + b3[4]), 4)]
        rooms_out.append(
            {
                "room_id": gid,
                "name": rname,
                "bbox": bbox2,
                "area_raw": round(area_m2, 4),
                "perimeter_raw": round(perim_m, 4),
                "centroid": centroid,
                "layer": storey_name,
            }
        )

    # 7. Extract building/MEP/civil elements
    raw_by_eid: dict[int, dict[str, Any]] = {}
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

        storey_name, storey_elev = _resolve_storey(eid)
        qvals = dict(elem_qtos.get(eid, {}))
        qlow = {k.lower(): v for k, v in qvals.items()}
        has_qto = bool(elem_has_qto.get(eid, False))

        # Evaluate 3D parametric / tessellated geometry when available
        gdata = _evaluate_product_geometry(parts, entities, l_scale, canonical_cls, placement_cache)

        # Evaluate IFCRELVOIDSELEMENT openings and subtract from pure geometry
        openings_meta: list[dict[str, Any]] = []
        if gdata is not None and eid in host_to_openings:
            is_slab_like = any(k in canonical_cls.lower() for k in ("slab", "roof", "footing", "pavement", "course", "ramp"))
            is_wall_like = any(k in canonical_cls.lower() for k in ("wall", "curtainwall", "plate", "covering"))
            host_thk = gdata["thickness"] if gdata["thickness"] > 1e-6 else gdata["height"]
            hb = gdata["bbox"]
            tot_cut_vol = 0.0
            tot_cut_area = 0.0
            for op_id in host_to_openings[eid]:
                op_ent = entities.get(op_id)
                if not op_ent:
                    continue
                op_parts = _split_top_level(op_ent[1])
                op_gid = _decode_step_str(op_parts[0]).strip() if len(op_parts) > 0 and op_parts[0] != "$" else f"OP_{op_id}"
                op_geom = _evaluate_product_geometry(op_parts, entities, l_scale, "IfcSlab", placement_cache)
                if op_geom is None:
                    continue
                ob = op_geom["bbox"]
                if is_slab_like:
                    op_area = op_geom.get("profile_area", op_geom["net_area"]) if op_geom.get("is_vert_extrude", True) else op_geom["net_area"]
                    if any(v != 0.0 for v in hb) and any(v != 0.0 for v in ob):
                        ov_z = max(0.0, min(hb[5], ob[5]) - max(hb[2], ob[2]))
                        cut_thk = ov_z if ov_z > 1e-6 else min(op_geom["height"], host_thk)
                    else:
                        cut_thk = min(op_geom["height"], host_thk)
                    cut_vol = op_area * cut_thk
                elif is_wall_like:
                    # Wall opening cut area = opening vertical face (width * height)
                    if op_geom.get("is_vert_extrude", True):
                        op_h = op_geom["height"]
                        op_w = max(ob[3] - ob[0], ob[4] - ob[1]) if any(v != 0.0 for v in ob) else op_geom["length"]
                        op_d = min(ob[3] - ob[0], ob[4] - ob[1]) if any(v != 0.0 for v in ob) else op_geom["thickness"]
                        op_area = op_w * op_h
                        cut_thk = min(op_d, host_thk) if op_d > 1e-6 else host_thk
                    else:
                        op_area = op_geom.get("profile_area", op_geom["net_area"])
                        cut_thk = min(op_geom.get("extrude_depth", host_thk), host_thk)
                    cut_vol = op_area * cut_thk
                else:
                    op_area = op_geom["net_area"]
                    cut_vol = min(op_geom["volume"], gdata["volume"])
                tot_cut_area += op_area
                tot_cut_vol += cut_vol
                openings_meta.append(
                    {
                        "global_id": op_gid,
                        "area_m2": round(op_area, 5),
                        "volume_m3": round(cut_vol, 5),
                    }
                )
            if tot_cut_vol > 0:
                gdata["volume"] = round(max(0.0, gdata["volume"] - tot_cut_vol), 5)
            if tot_cut_area > 0:
                gdata["net_area"] = round(max(0.0, gdata["net_area"] - tot_cut_area), 5)

        cls_low = canonical_cls.lower()
        is_mep_linear = any(k in cls_low for k in ("pipe", "duct", "flowsegment", "conduit"))

        length_m = _pick_si_qty(qlow, ("length", "overalllength", "perimeter"))
        width_m = _pick_si_qty(qlow, ("width", "thickness", "depth", "overallwidth"))
        height_m = _pick_si_qty(qlow, ("height", "overallheight", "clearheight"))

        # Direct OverallHeight / OverallWidth attributes on IFCDOOR / IFCWINDOW (indices 8, 9 in IFC2x3/IFC4)
        if etype in ("IFCDOOR", "IFCDOORSTANDARDCASE", "IFCWINDOW", "IFCWINDOWSTANDARDCASE"):
            if height_m <= 0 and len(parts) > 8:
                oh = _parse_float(parts[8])
                if oh is not None and oh > 0:
                    height_m = round(oh * l_scale, 4)
            if width_m <= 0 and len(parts) > 9:
                ow = _parse_float(parts[9])
                if ow is not None and ow > 0:
                    width_m = round(ow * l_scale, 4)

        area_keys = (
            ("outersurfacearea", "netarea", "netsidearea", "netfootprintarea", "area", "grossarea", "grosssidearea", "grossfootprintarea")
            if is_mep_linear
            else ("netarea", "netsidearea", "netfootprintarea", "outersurfacearea", "area", "grossarea", "grosssidearea", "grossfootprintarea")
        )
        net_area_m2 = _pick_si_qty(qlow, area_keys)
        net_volume_m3 = _pick_si_qty(qlow, ("netvolume", "volume", "grossvolume"))
        gross_weight_kg = _pick_si_qty(qlow, ("grossweight", "netweight", "weight", "mass"))

        # Prefer evaluated 3D geometry volume/area (matching native ifcopenshell.geom) and fall back to Qto_* when geometry is unavailable
        total_surf_m2 = net_area_m2
        bbox_3d = [0.0] * 6
        verts_2d: list[tuple[float, float]] = []
        if gdata is not None:
            bbox_3d = gdata["bbox"]
            verts_2d = gdata["footprint_pts"]
            total_surf_m2 = gdata["surface_area"] if gdata["surface_area"] > 0 else net_area_m2
            if gdata["volume"] > 1e-6:
                net_volume_m3 = gdata["volume"]
            if gdata["net_area"] > 1e-6 and not (is_mep_linear and qlow.get("outersurfacearea", 0.0) > 1e-6):
                net_area_m2 = gdata["net_area"]
            if length_m <= 0:
                length_m = gdata["length"]
            if width_m <= 0:
                width_m = gdata["thickness"]
            if height_m <= 0:
                height_m = gdata["height"]

        if net_area_m2 <= 0 and width_m > 0 and height_m > 0 and etype in (
            "IFCDOOR",
            "IFCDOORSTANDARDCASE",
            "IFCWINDOW",
            "IFCWINDOWSTANDARDCASE",
        ):
            net_area_m2 = round(width_m * height_m, 4)
            total_surf_m2 = max(total_surf_m2, net_area_m2)

        if net_volume_m3 <= 0 and net_area_m2 > 0 and width_m > 0 and "WALL" in etype:
            net_volume_m3 = round(net_area_m2 * width_m, 5)

        if total_surf_m2 <= 0:
            total_surf_m2 = net_area_m2

        has_quantified_geom = bool(net_volume_m3 > 0 or net_area_m2 > 0 or length_m > 0)

        rec = {
            "global_id": gid,
            "ifc_class": canonical_cls,
            "type_name": tname,
            "class_type_key": f"{canonical_cls}::{tname}",
            "name": raw_name or tname,
            "storey": storey_name,
            "storey_elevation_m": storey_elev,
            "source_file": spath.name,
            "net_volume_m3": round(net_volume_m3, 5),
            "net_area_m2": round(net_area_m2, 5),
            "total_surface_area_m2": round(total_surf_m2, 5),
            "length_m": round(length_m, 4),
            "width_or_thk_m": round(width_m, 4),
            "height_m": round(height_m, 4),
            "bbox_3d_m": bbox_3d,
            "verts_2d": verts_2d,
            "qto_pset_values": qvals,
            "has_qto_pset": has_qto,
            "has_geometry": has_quantified_geom,
            "gross_weight_kg": round(gross_weight_kg, 4),
            "extraction_backend": "pure_step_fallback",
            "is_aggregate_parent": False,
            "openings": openings_meta,
        }
        raw_by_eid[eid] = rec
        raw_elements.append(rec)

    # 8. Detect aggregate parent-child pairs (strip redundant parent container mesh if children carry geometry)
    aggregate_parents: list[dict[str, Any]] = []
    for pid, cids in parent_to_children.items():
        prec = raw_by_eid.get(pid)
        if prec is None:
            continue
        child_recs = [raw_by_eid[cid] for cid in cids if cid in raw_by_eid]
        if not child_recs:
            continue
        child_geom_count = sum(1 for c in child_recs if c["has_geometry"])
        parent_had_geom = bool(prec["has_geometry"])
        stripped = False
        prec["is_aggregate_parent"] = True
        if parent_had_geom and child_geom_count > 0:
            prec["net_volume_m3"] = 0.0
            prec["net_area_m2"] = 0.0
            prec["total_surface_area_m2"] = 0.0
            prec["length_m"] = 0.0
            prec["has_geometry"] = False
            stripped = True
        aggregate_parents.append(
            {
                "parent_global_id": prec["global_id"],
                "parent_class": prec["ifc_class"],
                "parent_name": prec["name"],
                "child_count": len(child_recs),
                "child_with_geometry_count": child_geom_count,
                "parent_had_geometry": parent_had_geom,
                "stripped_parent_geometry": stripped,
            }
        )

    step_meta = {
        "rooms": rooms_out,
        "aggregate_parents": aggregate_parents,
    }
    return schema, storeys_out, raw_elements, step_meta


def parse_ifc_step_file(spath: Path) -> tuple[str, dict[str, float | None], list[dict[str, Any]]]:
    """Parses an IFC file in pure Python, returning (schema, storeys_dict, raw_element_dicts)."""
    schema, storeys_out, raw_elements, _ = parse_ifc_step_file_full(spath)
    return schema, storeys_out, raw_elements
