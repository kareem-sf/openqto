"""Cross-platform local DWG -> DXF converter chain (ODA -> pycadkit -> cadkit-wasm -> LibreDWG) with entity-loss audit."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

INT_GROUP_CODES = (
    set(range(60, 80))
    | set(range(90, 100))
    | set(range(160, 180))
    | set(range(270, 290))
    | set(range(370, 390))
    | set(range(400, 410))
    | {420, 440, 450, 451, 452, 453}
)
FLOAT_GROUP_CODES = (
    set(range(10, 60))
    | set(range(110, 150))
    | set(range(210, 240))
    | set(range(460, 470))
)
# Non-geometric AutoCAD render/draw-order dictionary objects where LibreDWG emits malformed tag codes
SKIP_NON_GEOM_OBJECTS = {
    b"SORTENTSTABLE",
    b"ACDBNAVISWORKSMODELDEF",
    b"VBA_PROJECT",
    b"MATERIAL",
    b"VISUALSTYLE",
    b"RENDERENVIRONMENT",
    b"RENDERGLOBAL",
    b"MENTALRAYRENDERSETTINGS",
    b"RAPIDRTRENDERSETTINGS",
    b"SUN",
}
_DXF_CHILD_SUBRECORDS = {"VERTEX", "ATTRIB", "SEQEND", "BLOCK", "ENDBLK"}
_SIMPLE_CADKIT_KIND_TO_DXF = {
    "point": "POINT",
    "line": "LINE",
    "circle": "CIRCLE",
    "arc": "ARC",
    "ellipse": "ELLIPSE",
    "spline": "SPLINE",
    "text": "TEXT",
    "m_text": "MTEXT",
    "insert": "INSERT",
    "hatch": "HATCH",
    "dimension": "DIMENSION",
    "polygon": "HATCH",
    "leader": "LEADER",
    "image": "IMAGE",
    "viewport": "VIEWPORT",
}


@dataclass
class ConversionResult:
    dxf_path: Path
    converter_used: str
    elapsed_sec: float
    warnings: list[str]
    is_temporary: bool
    pre_entity_counts: dict[str, int] = field(default_factory=dict)
    post_entity_counts: dict[str, int] = field(default_factory=dict)
    dropped_entities: dict[str, int] = field(default_factory=dict)
    dropped_block_entities: dict[str, int] = field(default_factory=dict)


def _map_cadkit_entity_to_dxftypes(ent: dict[str, Any]) -> list[str]:
    """Maps a parsed cadkit DWG entity record to its canonical DXF entity type name(s)."""
    kind = ent.get("kind") or {}
    ktype = str(kind.get("type") or "")
    props = ent.get("props") or {}

    if ktype == "group":
        out: list[str] = []
        for child in kind.get("children") or []:
            if isinstance(child, dict):
                out.extend(_map_cadkit_entity_to_dxftypes(child))
        return out

    if ktype == "unknown":
        tname = str(kind.get("type_name") or "UNKNOWN")
        for pfx in ("dwg.", "dxf.", "dgn."):
            if tname.lower().startswith(pfx):
                tname = tname[len(pfx):]
                break
        return [tname.upper()]

    if ktype == "polyline":
        if (
            props.get("dwg.polyline_3d")
            or props.get("dwg.polyline_2d")
            or props.get("dxf.polyline_3d")
            or props.get("dxf.polyline_2d")
        ):
            return ["POLYLINE"]
        return ["LWPOLYLINE"]

    if ktype == "mesh":
        if (
            props.get("dwg.polyface")
            or props.get("dwg.polygon_mesh")
            or props.get("dxf.polyface")
            or props.get("dxf.polygon_mesh")
        ):
            return ["POLYLINE"]
        return ["MESH"]

    if ktype == "face":
        ft = props.get("dwg.face_type") or props.get("dxf.face_type")
        if ft:
            return [str(ft).upper()]
        return ["SOLID" if kind.get("filled") else "3DFACE"]

    return [_SIMPLE_CADKIT_KIND_TO_DXF.get(ktype, ktype.upper() or "UNKNOWN")]


def _extract_cadkit_pre_counts(doc: Any) -> tuple[dict[str, int], dict[str, int]]:
    """Counts Model Space and non-anonymous Block entities by DXF type from a pycadkit Document."""
    msp_counts: Counter[str] = Counter()
    blk_counts: Counter[str] = Counter()
    try:
        models = list(getattr(doc, "models", []) or [])
        design_models = [m for m in models if isinstance(m, dict) and m.get("kind") == "model"]
        target_models = design_models[:1] if design_models else models[:1]
        for m in target_models:
            if not isinstance(m, dict):
                continue
            for ent in m.get("entities") or []:
                if isinstance(ent, dict):
                    for dt in _map_cadkit_entity_to_dxftypes(ent):
                        msp_counts[dt] += 1

        for blk in list(getattr(doc, "blocks", []) or []):
            if not isinstance(blk, dict):
                continue
            bname = str(blk.get("name") or "")
            if not bname or bname.startswith("*"):
                continue
            for ent in blk.get("entities") or []:
                if isinstance(ent, dict):
                    for dt in _map_cadkit_entity_to_dxftypes(ent):
                        blk_counts[dt] += 1
    except Exception:
        pass
    return dict(msp_counts), dict(blk_counts)


def count_dxf_entities(dxf_path: Path) -> tuple[dict[str, int], dict[str, int]]:
    """Streaming O(1)-RAM ASCII DXF counter returning (modelspace_entity_counts, non_anon_block_entity_counts)."""
    msp_counts: Counter[str] = Counter()
    blk_counts: Counter[str] = Counter()
    in_entities = False
    in_blocks = False
    prev_was_section = False
    in_named_block = False
    awaiting_block_name = False
    cur_ent_type: str | None = None
    cur_pspace = 0

    with dxf_path.open("rb") as f:
        while True:
            c_line = f.readline()
            if not c_line:
                break
            v_line = f.readline()
            if not v_line:
                break

            c_strip = c_line.strip()
            if not c_strip:
                continue
            try:
                code = int(c_strip)
            except ValueError:
                continue

            val = v_line.strip().decode("latin-1", errors="replace")

            if code == 0:
                if in_entities and cur_ent_type and cur_pspace != 1 and cur_ent_type not in _DXF_CHILD_SUBRECORDS:
                    msp_counts[cur_ent_type] += 1
                cur_ent_type = None
                cur_pspace = 0

                if val == "SECTION":
                    prev_was_section = True
                elif val == "ENDSEC":
                    in_entities = False
                    in_blocks = False
                    in_named_block = False
                    awaiting_block_name = False
                    prev_was_section = False
                elif in_blocks:
                    prev_was_section = False
                    if val == "BLOCK":
                        awaiting_block_name = True
                        in_named_block = False
                    elif val == "ENDBLK":
                        awaiting_block_name = False
                        in_named_block = False
                    else:
                        awaiting_block_name = False
                        if in_named_block and val not in _DXF_CHILD_SUBRECORDS:
                            blk_counts[val] += 1
                elif in_entities:
                    prev_was_section = False
                    cur_ent_type = val
                else:
                    prev_was_section = False
            elif code == 2 and prev_was_section:
                prev_was_section = False
                in_entities = val == "ENTITIES"
                in_blocks = val == "BLOCKS"
            elif code == 2 and in_blocks and awaiting_block_name:
                awaiting_block_name = False
                in_named_block = bool(val) and not val.startswith("*")
            elif in_entities and code == 67:
                try:
                    cur_pspace = int(val)
                except ValueError:
                    pass

    return dict(msp_counts), dict(blk_counts)


def compute_dropped_entities(pre_counts: dict[str, int], post_counts: dict[str, int]) -> dict[str, int]:
    """Computes dropped entity counts per DXF type ordered deterministically by (-count, type)."""
    if not pre_counts:
        return {}
    diffs: list[tuple[str, int]] = []
    for etype, pre_cnt in pre_counts.items():
        lost = int(pre_cnt) - int(post_counts.get(etype, 0))
        if lost > 0:
            diffs.append((etype, lost))
    diffs.sort(key=lambda kv: (-kv[1], kv[0]))
    return dict(diffs)


def format_dropped_entities_summary(dropped: dict[str, int]) -> str:
    """Formats dropped entity counts as 'TYPE1 xN, TYPE2 xM' sorted by (-count, type)."""
    ordered = sorted(dropped.items(), key=lambda kv: (-int(kv[1]), kv[0]))
    return ", ".join(f"{et} x{cnt}" for et, cnt in ordered if cnt > 0)


def build_entity_loss_message(
    converter_used: str,
    pre_counts: dict[str, int],
    post_counts: dict[str, int],
    dropped_msp: dict[str, int],
    dropped_blk: dict[str, int] | None = None,
) -> str:
    """Builds a concise one-line engineering summary of all entity types lost during DWG -> DXF conversion."""
    clean_conv = converter_used.replace("cached_sanitized_dxf:", "")
    parts: list[str] = []
    if dropped_msp:
        pre_total = sum(pre_counts.values())
        post_total = sum(post_counts.values())
        lost_total = sum(dropped_msp.values())
        parts.append(
            f"DWG conversion ({clean_conv}) dropped {lost_total} of {pre_total} Model Space entities "
            f"({post_total} kept), dropped: {format_dropped_entities_summary(dropped_msp)}."
        )
    if dropped_blk:
        blk_lost = sum(dropped_blk.values())
        prefix = "Also dropped" if parts else f"DWG conversion ({clean_conv}) dropped"
        parts.append(f"{prefix} {blk_lost} block definition entities, dropped: {format_dropped_entities_summary(dropped_blk)}.")
    parts.append("Save as .dxf from AutoCAD if any dropped items carry takeoff quantities.")
    return " ".join(parts)


def sanitize_libredwg_dxf_inplace(raw_dxf: Path, clean_dxf: Path) -> int:
    """Streaming O(1)-RAM byte sanitizer fixing LibreDWG SORTENTSTABLE code-5 & empty numeric tag bugs."""
    fixed_tags = 0
    skip_entity = False
    in_objects = False
    in_thumbnail = False
    prev_was_section = False

    with raw_dxf.open("rb") as fin, clean_dxf.open("wb") as fout:
        while True:
            c_line = fin.readline()
            if not c_line:
                break
            v_line = fin.readline()
            if not v_line:
                break

            c_strip = c_line.strip()
            if not c_strip:
                continue
            try:
                code = int(c_strip)
            except ValueError:
                fixed_tags += 1
                continue

            v_clean = v_line.strip()

            if code == 0:
                skip_entity = False
                if v_clean == b"SECTION":
                    prev_was_section = True
                elif v_clean == b"ENDSEC":
                    in_objects = False
                    in_thumbnail = False
                    prev_was_section = False
                else:
                    prev_was_section = False
                    if in_objects and v_clean in SKIP_NON_GEOM_OBJECTS:
                        skip_entity = True
                        fixed_tags += 1
                        continue
            elif code == 2 and prev_was_section:
                prev_was_section = False
                in_objects = v_clean == b"OBJECTS"
                in_thumbnail = v_clean == b"THUMBNAILIMAGE"

            # Strip heavy binary preview thumbnail hex inside THUMBNAILIMAGE while preserving SECTION/ENDSEC!
            if in_thumbnail and code not in (0, 2):
                continue
            if skip_entity:
                continue

            if v_clean == b"":
                if code in INT_GROUP_CODES:
                    v_line = b"0\n"
                    fixed_tags += 1
                elif code in FLOAT_GROUP_CODES:
                    v_line = b"0.0\n"
                    fixed_tags += 1

            fout.write(c_line)
            fout.write(v_line)

    if raw_dxf != clean_dxf:
        raw_dxf.unlink(missing_ok=True)
    return fixed_tags


def _find_oda_converter() -> str | None:
    env_override = os.environ.get("QTO_ODA_PATH")
    if env_override and Path(env_override).exists():
        return env_override
    direct = shutil.which("ODAFileConverter")
    if direct:
        return direct

    system = platform.system()
    candidates: list[Path] = []
    if system == "Windows":
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        prog_files = Path(os.environ.get("PROGRAMFILES", "C:/Program Files"))
        for root in (local_app / "qto-engine" / "tools", local_app / "ODA", prog_files / "ODA"):
            if root.exists():
                candidates.extend(sorted(root.glob("**/ODAFileConverter.exe"), reverse=True))
    elif system == "Darwin":
        candidates.extend([
            Path("/Applications/ODAFileConverter.app/Contents/MacOS/ODAFileConverter"),
            Path.home() / "Applications/ODAFileConverter.app/Contents/MacOS/ODAFileConverter",
        ])
    else:
        candidates.extend([
            Path.home() / ".local/bin/ODAFileConverter",
            Path("/usr/bin/ODAFileConverter"),
            Path("/usr/local/bin/ODAFileConverter"),
        ])
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def _find_libredwg() -> tuple[str | None, dict[str, str]]:
    env = dict(os.environ)
    user_lib = Path.home() / ".local" / "lib"
    qto_tools_unix = Path.home() / ".local" / "share" / "qto-engine" / "tools"
    if user_lib.exists():
        env["LD_LIBRARY_PATH"] = f"{user_lib}:{env.get('LD_LIBRARY_PATH', '')}".rstrip(":")
        env["DYLD_LIBRARY_PATH"] = f"{user_lib}:{env.get('DYLD_LIBRARY_PATH', '')}".rstrip(":")

    env_override = os.environ.get("QTO_DWG2DXF_PATH")
    if env_override and Path(env_override).exists():
        return env_override, env

    search_paths = [
        Path.home() / ".local" / "bin" / "dwg2dxf",
        qto_tools_unix / "bin" / "dwg2dxf",
    ]
    if platform.system() == "Windows":
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        search_paths = [
            local_app / "qto-engine" / "tools" / "libredwg" / "dwg2dxf.exe",
            Path.home() / ".local" / "bin" / "dwg2dxf.exe",
        ]

    for p in search_paths:
        if p.exists():
            lib_dir = p.parent.parent / "lib"
            if lib_dir.exists():
                env["LD_LIBRARY_PATH"] = f"{lib_dir}:{env.get('LD_LIBRARY_PATH', '')}".rstrip(":")
            return str(p), env

    direct = shutil.which("dwg2dxf")
    if direct:
        return direct, env
    return None, env


def _detect_native_cadkit_slot() -> str | None:
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    if sys_name == "linux":
        if mach in ("x86_64", "amd64"):
            return "linux_x86_64"
        if mach in ("aarch64", "arm64"):
            return "linux_aarch64"
    return None


def _load_cadkit_module() -> Any | None:
    """Imports pycadkit (`cadkit`), auto-activating bundled Linux abi3 wheels when running in offline sandboxes."""
    import sys

    try:
        import cadkit  # type: ignore[import-not-found]

        return cadkit
    except ImportError:
        pass

    slot = _detect_native_cadkit_slot()
    if not slot:
        return None

    pkg_root = Path(__file__).resolve().parent.parent
    candidate_roots = [pkg_root / "_native_cadkit" / slot]
    skill_dir = os.environ.get("OPENQTO_SKILL_DIR", "").strip()
    if skill_dir:
        candidate_roots.append(Path(skill_dir) / "scripts" / "_native_cadkit" / slot)

    for cand in candidate_roots:
        if (cand / "cadkit").is_dir():
            cand_str = str(cand)
            if cand_str not in sys.path:
                sys.path.insert(0, cand_str)
            try:
                import cadkit  # type: ignore[import-not-found]

                return cadkit
            except ImportError:
                continue
    return None


def _convert_via_pycadkit(
    src: Path,
    target_dxf: Path,
) -> tuple[bool, list[str], dict[str, int], dict[str, int]]:
    """Converts DWG -> ASCII DXF directly in Python using pycadkit (MIT/Apache-2.0, zero external binaries)."""
    cadkit = _load_cadkit_module()
    if cadkit is None:
        return False, [], {}, {}

    try:
        doc = cadkit.read(str(src))
        pre_msp, pre_blk = _extract_cadkit_pre_counts(doc)
        if hasattr(doc, "to_dxf_bytes"):
            raw_bytes = bytes(doc.to_dxf_bytes())
        else:
            raw_bytes = str(doc.to_dxf()).encode("utf-8")
        if len(raw_bytes) <= 128:
            return False, ["pycadkit returned an empty DXF payload."], {}, {}
        target_dxf.write_bytes(raw_bytes)
        warns: list[str] = []
        raw_warns = getattr(doc, "warnings", None)
        if callable(raw_warns):
            raw_warns = raw_warns()
        if isinstance(raw_warns, (list, tuple)):
            non_entity_warns = [
                w for w in raw_warns
                if not (isinstance(w, dict) and w.get("code") == "dwg.unsupported_entity")
            ]
            if non_entity_warns:
                warns.append(f"pycadkit reported {len(non_entity_warns)} DWG read warning(s) while converting to DXF.")
        return True, warns, pre_msp, pre_blk
    except Exception as exc:
        target_dxf.unlink(missing_ok=True)
        return False, [f"pycadkit DWG conversion skipped: {exc}"], {}, {}


def _find_node_binary() -> str | None:
    """Locates Node.js across standard PATH and common non-login installation directories."""
    for name in ("node", "nodejs"):
        found = shutil.which(name)
        if found:
            return found

    extra_candidates: list[Path] = [
        Path("/usr/local/bin/node"),
        Path("/opt/homebrew/bin/node"),
        Path("/usr/bin/node"),
        Path.home() / ".volta" / "bin" / "node",
    ]
    nvm_dir = Path.home() / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        extra_candidates.extend(sorted(nvm_dir.glob("*/bin/node"), reverse=True))
    if platform.system() == "Windows":
        prog = Path(os.environ.get("PROGRAMFILES", "C:/Program Files"))
        extra_candidates.append(prog / "nodejs" / "node.exe")

    for cand in extra_candidates:
        try:
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        except OSError:
            continue
    return None


def _find_cadkit_wasm_runner() -> tuple[str, Path] | None:
    """Locates Node.js and a trusted dwg2dxf.mjs + cadkit-wasm runner for offline sandbox DWG conversion."""
    node_bin = _find_node_binary()
    if not node_bin:
        return None

    candidates: list[Path] = []
    for env_key in ("OPENQTO_CADKIT_RUNNER", "OPENQTO_DWG_WASM_RUNNER"):
        env_runner = os.environ.get(env_key, "").strip()
        if env_runner:
            candidates.append(Path(env_runner))
    env_dir = os.environ.get("OPENQTO_CADKIT_WASM_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir) / "dwg2dxf.mjs")
    skill_dir = os.environ.get("OPENQTO_SKILL_DIR", "").strip()
    if skill_dir:
        candidates.append(Path(skill_dir) / "scripts" / "dwg2dxf.mjs")

    pkg_dir = Path(__file__).resolve().parent
    candidates.extend([
        pkg_dir / "_cadkit_wasm" / "dwg2dxf.mjs",
        pkg_dir.parent / "skills" / "openqto" / "scripts" / "dwg2dxf.mjs",
        pkg_dir.parent / "scripts" / "dwg2dxf.mjs",
    ])
    for cand in candidates:
        try:
            if cand.exists() and cand.is_file() and not cand.is_symlink():
                return node_bin, cand.resolve()
        except OSError:
            continue
    return None


def _ensure_private_cache_dir(path: Path) -> bool:
    """Ensures ``path`` is a non-symlink directory owned by the current UID with 0o700 permissions on POSIX."""
    try:
        if path.is_symlink():
            return False
        if path.exists():
            if not path.is_dir():
                return False
            if hasattr(os, "getuid"):
                st = path.lstat()
                if st.st_uid != os.getuid():
                    return False
                try:
                    os.chmod(path, 0o700)
                except OSError:
                    pass
            return True
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
        if path.is_symlink():
            return False
        if hasattr(os, "getuid"):
            st = path.lstat()
            if st.st_uid != os.getuid():
                return False
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass
        return True
    except OSError:
        return False


def _default_dwg_cache_dir() -> Path:
    """Returns a private, UID-scoped DWG->DXF cache directory (0o700 on POSIX)."""
    candidates: list[Path] = []
    if hasattr(os, "getuid"):
        uid = os.getuid()
        candidates.append(Path(tempfile.gettempdir()) / f"openqto_dwg_cache_{uid}")
        try:
            candidates.append(Path.home() / ".cache" / "openqto" / "dwg_cache")
        except Exception:
            pass
    else:
        candidates.append(Path(tempfile.gettempdir()) / "openqto_dwg_cache")

    for cand in candidates:
        if _ensure_private_cache_dir(cand):
            return cand

    uid_tag = str(os.getuid()) if hasattr(os, "getuid") else "user"
    return Path(tempfile.mkdtemp(prefix=f"openqto_dwg_cache_{uid_tag}_"))


def _probe_dwg_pre_counts(src: Path) -> tuple[dict[str, int], dict[str, int]]:
    """Best-effort pre-conversion DWG entity count probe via pycadkit when external binary converters run."""
    try:
        cadkit = _load_cadkit_module()
        if cadkit is None:
            return {}, {}
        doc = cadkit.read(str(src))
        return _extract_cadkit_pre_counts(doc)
    except Exception:
        return {}, {}


def _finalize_conversion_result(
    target_dxf: Path,
    target_meta: Path,
    converter_used: str,
    elapsed_sec: float,
    warnings: list[str],
    pre_msp: dict[str, int],
    pre_blk: dict[str, int],
) -> ConversionResult:
    post_msp, post_blk = count_dxf_entities(target_dxf)
    dropped_msp = compute_dropped_entities(pre_msp, post_msp)
    dropped_blk = compute_dropped_entities(pre_blk, post_blk)

    final_warnings = list(warnings)
    if dropped_msp or dropped_blk:
        final_warnings.append(
            build_entity_loss_message(converter_used, pre_msp, post_msp, dropped_msp, dropped_blk)
        )

    try:
        target_meta.write_text(
            json.dumps(
                {
                    "converter_used": converter_used,
                    "warnings": final_warnings,
                    "pre_entity_counts": pre_msp,
                    "post_entity_counts": post_msp,
                    "dropped_entities": dropped_msp,
                    "dropped_block_entities": dropped_blk,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass

    return ConversionResult(
        dxf_path=target_dxf,
        converter_used=converter_used,
        elapsed_sec=elapsed_sec,
        warnings=final_warnings,
        is_temporary=False,
        pre_entity_counts=pre_msp,
        post_entity_counts=post_msp,
        dropped_entities=dropped_msp,
        dropped_block_entities=dropped_blk,
    )


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def ensure_dxf(input_path: Path, cache_dir: Path | None = None) -> ConversionResult:
    """Returns a readable sanitized DXF path, converting DWG via ODA -> pycadkit -> cadkit-wasm -> LibreDWG."""
    src = input_path.resolve()
    if not src.exists():
        raise FileNotFoundError(f"Input CAD file not found: {src}")

    suffix = src.suffix.lower()
    if suffix == ".dxf":
        return ConversionResult(
            dxf_path=src,
            converter_used="native_dxf",
            elapsed_sec=0.0,
            warnings=[],
            is_temporary=False,
        )

    if suffix != ".dwg":
        raise ValueError(f"Unsupported CAD extension '{suffix}'. Expected .dwg or .dxf")

    with src.open("rb") as fh:
        head_bytes = fh.read(256)
    stripped_head = head_bytes.lstrip()
    if (
        stripped_head.startswith((b"0\nSECTION", b"0\r\nSECTION", b"999\n", b"999\r\n", b"AutoCAD Binary DXF"))
        and b"SECTION" in head_bytes
    ):
        return ConversionResult(
            dxf_path=src,
            converter_used="native_dxf",
            elapsed_sec=0.0,
            warnings=["Input file has a .dwg extension but already contains DXF content; read directly."],
            is_temporary=False,
        )

    # Use a private UID-scoped temp directory by default to avoid polluting or exposing user project files
    sha = _file_sha256(src)[:20]
    if cache_dir is not None:
        out_dir = cache_dir
        out_dir.mkdir(parents=True, exist_ok=True)
    else:
        out_dir = _default_dwg_cache_dir()
    target_dxf = out_dir / f"{src.stem}_{sha}.dxf"
    target_meta = out_dir / f"{src.stem}_{sha}.meta.json"

    if (
        target_dxf.exists()
        and not target_dxf.is_symlink()
        and target_dxf.stat().st_size > 128
        and target_meta.exists()
        and not target_meta.is_symlink()
    ):
        try:
            meta = json.loads(target_meta.read_text(encoding="utf-8"))
            orig_conv = str(meta.get("converter_used") or "cached")
            return ConversionResult(
                dxf_path=target_dxf,
                converter_used=f"cached_sanitized_dxf:{orig_conv}",
                elapsed_sec=0.0,
                warnings=list(meta.get("warnings") or []),
                is_temporary=False,
                pre_entity_counts=dict(meta.get("pre_entity_counts") or {}),
                post_entity_counts=dict(meta.get("post_entity_counts") or {}),
                dropped_entities=dict(meta.get("dropped_entities") or {}),
                dropped_block_entities=dict(meta.get("dropped_block_entities") or {}),
            )
        except Exception:
            pass

    warnings: list[str] = []
    t0 = time.perf_counter()

    # 1. Preferred Tier (when locally installed): ODA File Converter
    oda_bin = _find_oda_converter()
    if oda_bin:
        with tempfile.TemporaryDirectory(prefix="qto_oda_") as tmp_oda:
            tmp_p = Path(tmp_oda)
            in_stage = tmp_p / "in"
            out_stage = tmp_p / "out"
            in_stage.mkdir()
            out_stage.mkdir()
            # Stage using a fixed safe alphanumeric filename so wildcards (*, ?) or leading dashes in src.name never alter ODA CLI behavior
            safe_stage_name = "input.dwg"
            shutil.copy2(src, in_stage / safe_stage_name)
            cmd = [oda_bin, str(in_stage), str(out_stage), "ACAD2018", "DXF", "0", "1", safe_stage_name]
            if platform.system() == "Linux" and not os.environ.get("DISPLAY") and shutil.which("xvfb-run"):
                cmd = ["xvfb-run", "-a", *cmd]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
            produced = out_stage / "input.dxf"
            if proc.returncode == 0 and produced.exists() and produced.stat().st_size > 0:
                shutil.move(str(produced), str(target_dxf))
                pre_msp, pre_blk = _probe_dwg_pre_counts(src)
                return _finalize_conversion_result(
                    target_dxf=target_dxf,
                    target_meta=target_meta,
                    converter_used="ODAFileConverter",
                    elapsed_sec=round(time.perf_counter() - t0, 4),
                    warnings=warnings,
                    pre_msp=pre_msp,
                    pre_blk=pre_blk,
                )
        warnings.append("ODAFileConverter failed; trying built-in cadkit converter.")

    # 2. Built-in Python Tier (zero external binaries): pycadkit
    ok_pycadkit, pycadkit_warns, pre_msp_py, pre_blk_py = _convert_via_pycadkit(src, target_dxf)
    warnings.extend(pycadkit_warns)
    if ok_pycadkit:
        return _finalize_conversion_result(
            target_dxf=target_dxf,
            target_meta=target_meta,
            converter_used="pycadkit",
            elapsed_sec=round(time.perf_counter() - t0, 4),
            warnings=warnings,
            pre_msp=pre_msp_py,
            pre_blk=pre_blk_py,
        )

    # 3. Built-in Offline Skill Tier (ChatGPT / Claude sandboxes): cadkit-wasm via Node.js
    wasm_runner = _find_cadkit_wasm_runner()
    if wasm_runner is not None:
        node_bin, runner_script = wasm_runner
        wasm_report_tmp = out_dir / f"{src.stem}_{sha}_wasm_report.json"
        proc = subprocess.run(
            [node_bin, str(runner_script), str(src), str(target_dxf), str(wasm_report_tmp)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode == 0 and target_dxf.exists() and target_dxf.stat().st_size > 128:
            if proc.stderr.strip():
                warnings.append(f"cadkit-wasm note: {proc.stderr.strip()[:240]}")
            pre_msp_wasm: dict[str, int] = {}
            pre_blk_wasm: dict[str, int] = {}
            raw_rep_txt = ""
            if wasm_report_tmp.exists():
                raw_rep_txt = wasm_report_tmp.read_text(encoding="utf-8", errors="replace").strip()
                wasm_report_tmp.unlink(missing_ok=True)
            elif proc.stdout.strip():
                raw_rep_txt = proc.stdout.strip().splitlines()[-1]
            if raw_rep_txt:
                try:
                    rep_obj = json.loads(raw_rep_txt)
                    pre_msp_wasm = {str(k): int(v) for k, v in (rep_obj.get("pre_entity_counts") or {}).items()}
                    pre_blk_wasm = {str(k): int(v) for k, v in (rep_obj.get("pre_block_entity_counts") or {}).items()}
                except Exception:
                    pass
            return _finalize_conversion_result(
                target_dxf=target_dxf,
                target_meta=target_meta,
                converter_used="cadkit-wasm",
                elapsed_sec=round(time.perf_counter() - t0, 4),
                warnings=warnings,
                pre_msp=pre_msp_wasm,
                pre_blk=pre_blk_wasm,
            )
        wasm_report_tmp.unlink(missing_ok=True)
        target_dxf.unlink(missing_ok=True)
        warnings.append(f"cadkit-wasm conversion failed: {(proc.stderr or proc.stdout).strip()[:240]}")

    # 4. Portable Fallback Tier: LibreDWG (dwg2dxf) + Streaming DXF Tag Sanitizer
    dwg2dxf_bin, env = _find_libredwg()
    if dwg2dxf_bin:
        raw_tmp = out_dir / f"{src.stem}_{sha}_raw.dxf"
        cmd = [dwg2dxf_bin, "-y", "-o", str(raw_tmp), str(src)]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120, check=False)
        if raw_tmp.exists() and raw_tmp.stat().st_size > 128:
            pre_msp_ldwg, pre_blk_ldwg = _probe_dwg_pre_counts(src)
            if not pre_msp_ldwg:
                pre_msp_ldwg, pre_blk_ldwg = count_dxf_entities(raw_tmp)
            fixed_cnt = sanitize_libredwg_dxf_inplace(raw_tmp, target_dxf)
            warnings.append(
                f"Converted via LibreDWG (dwg2dxf) + streaming DXF sanitizer ({fixed_cnt} non-geometric/malformed tags cleaned)."
            )
            return _finalize_conversion_result(
                target_dxf=target_dxf,
                target_meta=target_meta,
                converter_used="LibreDWG_dwg2dxf+sanitizer",
                elapsed_sec=round(time.perf_counter() - t0, 4),
                warnings=warnings,
                pre_msp=pre_msp_ldwg,
                pre_blk=pre_blk_ldwg,
            )
        raw_tmp.unlink(missing_ok=True)
        warnings.append(
            f"LibreDWG failed (exit {proc.returncode}): {(proc.stderr or proc.stdout)[:240]}"
        )

    detail = f" Details: {' | '.join(warnings)}" if warnings else ""
    raise RuntimeError(
        "Unable to convert this .dwg file automatically in the current environment. "
        "Please save the drawing from AutoCAD as .dxf (File -> Save As -> AutoCAD DXF) and re-attach it, "
        "or install pycadkit (pip install pycadkit) / ODA File Converter locally."
        + detail
    )
