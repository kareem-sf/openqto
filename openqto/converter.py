"""Cross-platform local DWG -> DXF converter chain (ODA -> LibreDWG dwg2dxf) with streaming DXF sanitizer."""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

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


@dataclass
class ConversionResult:
    dxf_path: Path
    converter_used: str
    elapsed_sec: float
    warnings: list[str]
    is_temporary: bool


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


def _convert_via_pycadkit(src: Path, target_dxf: Path) -> tuple[bool, list[str]]:
    """Converts DWG -> ASCII DXF directly in Python using pycadkit (MIT/Apache-2.0, zero external binaries)."""
    try:
        import cadkit  # type: ignore[import-not-found]
    except ImportError:
        return False, []

    try:
        doc = cadkit.read(str(src))
        if hasattr(doc, "to_dxf_bytes"):
            raw_bytes = bytes(doc.to_dxf_bytes())
        else:
            raw_bytes = str(doc.to_dxf()).encode("utf-8")
        if len(raw_bytes) <= 128:
            return False, ["pycadkit returned an empty DXF payload."]
        target_dxf.write_bytes(raw_bytes)
        warns: list[str] = []
        raw_warns = getattr(doc, "warnings", None)
        if callable(raw_warns):
            raw_warns = raw_warns()
        if isinstance(raw_warns, (list, tuple)) and raw_warns:
            warns.append(f"pycadkit reported {len(raw_warns)} DWG read warning(s) while converting to DXF.")
        return True, warns
    except Exception as exc:
        target_dxf.unlink(missing_ok=True)
        return False, [f"pycadkit DWG conversion skipped: {exc}"]


def _find_cadkit_wasm_runner() -> tuple[str, Path] | None:
    """Locates Node.js and a bundled dwg2dxf.mjs + cadkit-wasm runner for offline sandbox DWG conversion."""
    node_bin = shutil.which("node")
    if not node_bin:
        return None

    candidates: list[Path] = []
    env_runner = os.environ.get("OPENQTO_DWG_WASM_RUNNER")
    if env_runner:
        candidates.append(Path(env_runner))
    env_dir = os.environ.get("OPENQTO_CADKIT_WASM_DIR")
    if env_dir:
        candidates.append(Path(env_dir) / "dwg2dxf.mjs")

    pkg_dir = Path(__file__).resolve().parent
    candidates.extend([
        pkg_dir / "_cadkit_wasm" / "dwg2dxf.mjs",
        pkg_dir.parent / "scripts" / "dwg2dxf.mjs",
        Path.cwd() / "scripts" / "dwg2dxf.mjs",
    ])
    for cand in candidates:
        try:
            if cand.exists() and cand.is_file():
                return node_bin, cand.resolve()
        except OSError:
            continue
    return None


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

    # Use system temp directory by default to avoid polluting or filling user project directories
    sha = _file_sha256(src)[:20]
    out_dir = cache_dir or (Path(tempfile.gettempdir()) / "qto_dwg_cache")
    out_dir.mkdir(parents=True, exist_ok=True)
    target_dxf = out_dir / f"{src.stem}_{sha}.dxf"

    if target_dxf.exists() and target_dxf.stat().st_size > 128:
        return ConversionResult(
            dxf_path=target_dxf,
            converter_used="cached_sanitized_dxf",
            elapsed_sec=0.0,
            warnings=[],
            is_temporary=False,
        )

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
            shutil.copy2(src, in_stage / src.name)
            cmd = [oda_bin, str(in_stage), str(out_stage), "ACAD2018", "DXF", "0", "1", src.name]
            if platform.system() == "Linux" and not os.environ.get("DISPLAY") and shutil.which("xvfb-run"):
                cmd = ["xvfb-run", "-a", *cmd]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
            produced = out_stage / f"{src.stem}.dxf"
            if proc.returncode == 0 and produced.exists() and produced.stat().st_size > 0:
                shutil.move(str(produced), str(target_dxf))
                return ConversionResult(
                    dxf_path=target_dxf,
                    converter_used="ODAFileConverter",
                    elapsed_sec=round(time.perf_counter() - t0, 4),
                    warnings=warnings,
                    is_temporary=False,
                )
        warnings.append("ODAFileConverter failed; trying built-in cadkit converter.")

    # 2. Built-in Python Tier (zero external binaries): pycadkit
    ok_pycadkit, pycadkit_warns = _convert_via_pycadkit(src, target_dxf)
    warnings.extend(pycadkit_warns)
    if ok_pycadkit:
        return ConversionResult(
            dxf_path=target_dxf,
            converter_used="pycadkit",
            elapsed_sec=round(time.perf_counter() - t0, 4),
            warnings=warnings,
            is_temporary=False,
        )

    # 3. Built-in Offline Skill Tier (ChatGPT / Claude sandboxes): cadkit-wasm via Node.js
    wasm_runner = _find_cadkit_wasm_runner()
    if wasm_runner is not None:
        node_bin, runner_script = wasm_runner
        proc = subprocess.run(
            [node_bin, str(runner_script), str(src), str(target_dxf)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode == 0 and target_dxf.exists() and target_dxf.stat().st_size > 128:
            if proc.stderr.strip():
                warnings.append(f"cadkit-wasm note: {proc.stderr.strip()[:240]}")
            return ConversionResult(
                dxf_path=target_dxf,
                converter_used="cadkit-wasm",
                elapsed_sec=round(time.perf_counter() - t0, 4),
                warnings=warnings,
                is_temporary=False,
            )
        target_dxf.unlink(missing_ok=True)
        warnings.append(f"cadkit-wasm conversion failed: {(proc.stderr or proc.stdout).strip()[:240]}")

    # 4. Portable Fallback Tier: LibreDWG (dwg2dxf) + Streaming DXF Tag Sanitizer
    dwg2dxf_bin, env = _find_libredwg()
    if dwg2dxf_bin:
        raw_tmp = out_dir / f"{src.stem}_{sha}_raw.dxf"
        cmd = [dwg2dxf_bin, "-y", "-o", str(raw_tmp), str(src)]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120, check=False)
        if raw_tmp.exists() and raw_tmp.stat().st_size > 128:
            fixed_cnt = sanitize_libredwg_dxf_inplace(raw_tmp, target_dxf)
            warnings.append(
                f"Converted via LibreDWG (dwg2dxf) + streaming DXF sanitizer ({fixed_cnt} non-geometric/malformed tags cleaned)."
            )
            return ConversionResult(
                dxf_path=target_dxf,
                converter_used="LibreDWG_dwg2dxf+sanitizer",
                elapsed_sec=round(time.perf_counter() - t0, 4),
                warnings=warnings,
                is_temporary=False,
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
