#!/usr/bin/env python3
"""Builds the self-contained, offline-ready OpenQTO Agent Skill archive (dist/openqto-skill.zip).

Compatible with:
- ChatGPT (Plugins -> Skills -> Upload from your computer, <= 25 MB)
- Claude (Customize -> Skills -> Upload a skill, <= 30 MB)
- Gemini (Skills -> Upload skill, <= 100 files / 100 MB)

Archive contains <= 10 files (~16 MB total):
  openqto/SKILL.md
  openqto/NOTICE
  openqto/references/mapping_and_sheetspec.md
  openqto/scripts/openqto_run.py
  openqto/scripts/openqto_vendor.pyz      (openqto + pure-Python ezdxf/pypdf/fontTools/pyparsing + Linux pycadkit & pypdfium2)
  openqto/scripts/dwg2dxf.mjs
  openqto/scripts/cadkit_wasm/node/cadkit_wasm.js
  openqto/scripts/cadkit_wasm/web/cadkit_wasm_bg.wasm
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CADKIT_WASM_VERSION = "0.5.8"
CADKIT_WASM_URL = (
    f"https://github.com/TNYCL/cadkit/releases/download/"
    f"v{CADKIT_WASM_VERSION}/cadkit-wasm-{CADKIT_WASM_VERSION}.tgz"
)
PURE_VENDOR_SPECS = [
    "ezdxf>=1.3.0",
    "pypdf>=5.0.0",
    "pyparsing>=3.0.0",
    "fonttools>=4.40.0",
    "typing_extensions>=4.8.0",
]
NATIVE_CADKIT_PLATFORMS: tuple[tuple[str, str], ...] = (
    ("linux_x86_64", "manylinux2014_x86_64"),
    ("linux_aarch64", "manylinux2014_aarch64"),
)
NATIVE_PDFIUM_PLATFORMS: tuple[tuple[str, str], ...] = (
    ("linux_x86_64", "manylinux_2_17_x86_64"),
    ("linux_aarch64", "manylinux_2_17_aarch64"),
)
KEEP_TOP_DIRS = {"ezdxf", "pypdf", "fontTools", "pyparsing"}
KEEP_TOP_FILES = {"typing_extensions.py"}


def _stage_native_cadkit_wheels(work_dir: Path, stage_dir: Path) -> None:
    """Downloads cp39-abi3 Linux pycadkit wheels (Python 3.9-3.14+ portable) for Node-free sandbox DWG support."""
    for slot, pip_platform in NATIVE_CADKIT_PLATFORMS:
        plat_wheels = work_dir / "native_wheels" / slot
        plat_wheels.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "download",
                "--only-binary=:all:",
                f"--platform={pip_platform}",
                "--python-version=3.11",
                "--implementation=cp",
                "--no-deps",
                "-d",
                str(plat_wheels),
                f"pycadkit=={CADKIT_WASM_VERSION}",
            ],
            check=True,
        )
        whls = sorted(plat_wheels.glob("pycadkit-*.whl"))
        if not whls:
            raise FileNotFoundError(f"Failed to download pycadkit wheel for {pip_platform}")
        slot_stage = stage_dir / "_native_cadkit" / slot
        with zipfile.ZipFile(str(whls[0]), "r") as zf:
            for member in zf.infolist():
                name = member.filename
                if name.endswith("/") or "__pycache__" in name:
                    continue
                if name.split("/", 1)[0] == "cadkit":
                    target = slot_stage / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(zf.read(member))


def _stage_native_pdfium_wheels(work_dir: Path, stage_dir: Path) -> None:
    """Downloads py3-none Linux pypdfium2 wheels (Chromium PDFium via ctypes) for offline sandbox PDF rendering & text."""
    for slot, pip_platform in NATIVE_PDFIUM_PLATFORMS:
        plat_wheels = work_dir / "native_pdfium_wheels" / slot
        plat_wheels.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "download",
                "--only-binary=:all:",
                f"--platform={pip_platform}",
                "--python-version=3.11",
                "--implementation=cp",
                "--no-deps",
                "-d",
                str(plat_wheels),
                "pypdfium2>=4.30.0",
            ],
            check=True,
        )
        whls = sorted(plat_wheels.glob("pypdfium2-*.whl"))
        if not whls:
            raise FileNotFoundError(f"Failed to download pypdfium2 wheel for {pip_platform}")
        slot_stage = stage_dir / "_native_pdfium" / slot
        with zipfile.ZipFile(str(whls[0]), "r") as zf:
            for member in zf.infolist():
                name = member.filename
                if name.endswith("/") or "__pycache__" in name:
                    continue
                top = name.split("/", 1)[0]
                if top in ("pypdfium2", "pypdfium2_raw"):
                    target = slot_stage / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(zf.read(member))


def _build_vendor_pyz(
    work_dir: Path,
    out_pyz: Path,
    *,
    include_native_cadkit: bool = True,
    include_native_pdfium: bool = True,
) -> None:
    wheels_dir = work_dir / "wheels"
    wheels_dir.mkdir(parents=True, exist_ok=True)
    stage_dir = work_dir / "vendor_stage"
    stage_dir.mkdir(parents=True, exist_ok=True)

    # Download pure-Python wheels only (no platform-specific C extensions in top-level vendor path)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "download",
            "--only-binary=:all:",
            "--platform=any",
            "--no-deps",
            "-d",
            str(wheels_dir),
            *PURE_VENDOR_SPECS,
        ],
        check=True,
    )

    for whl in sorted(wheels_dir.glob("*.whl")):
        with zipfile.ZipFile(str(whl), "r") as zf:
            for member in zf.infolist():
                name = member.filename
                if name.endswith("/") or "__pycache__" in name:
                    continue
                top = name.split("/", 1)[0]
                if top in KEEP_TOP_DIRS or name in KEEP_TOP_FILES:
                    # Skip compiled .so/.pyd accelerators for pure-Python packages
                    if name.endswith((".so", ".pyd", ".dll", ".dylib")):
                        continue
                    target = stage_dir / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(zf.read(member))

    if include_native_cadkit:
        _stage_native_cadkit_wheels(work_dir, stage_dir)
    if include_native_pdfium:
        _stage_native_pdfium_wheels(work_dir, stage_dir)

    # Copy openqto package source cleanly
    openqto_dst = stage_dir / "openqto"
    shutil.copytree(
        REPO_ROOT / "openqto",
        openqto_dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )

    with zipfile.ZipFile(str(out_pyz), "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zout:
        for file_path in sorted(stage_dir.rglob("*")):
            if file_path.is_file():
                rel = file_path.relative_to(stage_dir).as_posix()
                zout.write(str(file_path), arcname=rel)


def _fetch_cadkit_wasm(work_dir: Path, local_tgz: Path | None = None) -> tuple[Path, Path]:
    tgz_path = local_tgz if (local_tgz and local_tgz.exists()) else (work_dir / f"cadkit-wasm-{CADKIT_WASM_VERSION}.tgz")
    if not tgz_path.exists():
        print(f"Downloading cadkit-wasm v{CADKIT_WASM_VERSION} from {CADKIT_WASM_URL} ...")
        urllib.request.urlretrieve(CADKIT_WASM_URL, str(tgz_path))

    extract_dir = work_dir / "cadkit_wasm_extract"
    extract_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(str(tgz_path), "r:gz") as tf:
        try:
            tf.extractall(str(extract_dir), filter="data")
        except TypeError:
            tf.extractall(str(extract_dir))

    node_js = extract_dir / "package" / "node" / "cadkit_wasm.js"
    wasm_bin = extract_dir / "package" / "web" / "cadkit_wasm_bg.wasm"
    if not node_js.exists() or not wasm_bin.exists():
        raise FileNotFoundError(f"Expected cadkit-wasm node/web assets missing in {tgz_path}")
    return node_js, wasm_bin


def build_skill_zip(
    out_zip: Path,
    cadkit_tgz: Path | None = None,
    license_file: Path | None = None,
) -> Path:
    skill_src = REPO_ROOT / "skills" / "openqto"
    skill_md = skill_src / "SKILL.md"
    if not skill_md.exists():
        raise FileNotFoundError(f"Missing {skill_md}")

    # Validate SKILL.md description length (Claude Web limit: <= 200 chars)
    for line in skill_md.read_text(encoding="utf-8").splitlines():
        if line.startswith("description:"):
            desc = line.split(":", 1)[1].strip().strip('"').strip("'")
            if len(desc) > 200:
                raise ValueError(
                    f"SKILL.md description is {len(desc)} chars (must be <= 200 chars for Claude/ChatGPT/Gemini compatibility)."
                )
            break

    out_zip.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="openqto_skill_build_") as tmp:
        work_dir = Path(tmp)
        vendor_pyz = work_dir / "openqto_vendor.pyz"
        _build_vendor_pyz(work_dir, vendor_pyz)
        node_js, wasm_bin = _fetch_cadkit_wasm(work_dir, local_tgz=cadkit_tgz)

        entries: list[tuple[Path, str]] = [
            (skill_md, "openqto/SKILL.md"),
            (REPO_ROOT / "LICENSE", "openqto/LICENSE"),
            (REPO_ROOT / "COMMERCIAL.md", "openqto/COMMERCIAL.md"),
            (REPO_ROOT / "NOTICE", "openqto/NOTICE"),
            (skill_src / "references" / "mapping_and_sheetspec.md", "openqto/references/mapping_and_sheetspec.md"),
            (skill_src / "scripts" / "openqto_run.py", "openqto/scripts/openqto_run.py"),
            (vendor_pyz, "openqto/scripts/openqto_vendor.pyz"),
            (skill_src / "scripts" / "dwg2dxf.mjs", "openqto/scripts/dwg2dxf.mjs"),
            (node_js, "openqto/scripts/cadkit_wasm/node/cadkit_wasm.js"),
            (wasm_bin, "openqto/scripts/cadkit_wasm/web/cadkit_wasm_bg.wasm"),
        ]
        if license_file is not None:
            if not license_file.exists():
                raise FileNotFoundError(f"Missing commercial license file: {license_file}")
            entries.append((license_file, "openqto/openqto-license.json"))

        with zipfile.ZipFile(str(out_zip), "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for src_file, arcname in entries:
                if not src_file.exists():
                    raise FileNotFoundError(f"Missing asset for skill archive: {src_file}")
                comp = zipfile.ZIP_STORED if arcname.endswith(".pyz") else zipfile.ZIP_DEFLATED
                zf.write(str(src_file), arcname=arcname, compress_type=comp)

    size_mb = out_zip.stat().st_size / (1024 * 1024)
    with zipfile.ZipFile(str(out_zip), "r") as zf:
        file_count = len(zf.namelist())
    if file_count > 100:
        raise RuntimeError(f"Skill ZIP has {file_count} files (exceeds 100-file Gemini limit).")
    if size_mb > 25.0:
        raise RuntimeError(f"Skill ZIP is {size_mb:.2f} MB (exceeds 25 MB ChatGPT limit).")

    print(f"Built {out_zip} ({size_mb:.2f} MB, {file_count} files)")
    return out_zip


def main() -> int:
    ap = argparse.ArgumentParser(description="Build self-contained openqto-skill.zip for ChatGPT, Claude, and Gemini")
    ap.add_argument(
        "-o",
        "--out",
        default=str(REPO_ROOT / "dist" / "openqto-skill.zip"),
        help="Output path for openqto-skill.zip",
    )
    ap.add_argument(
        "--cadkit-tgz",
        default=None,
        help="Optional pre-downloaded cadkit-wasm-*.tgz path (avoids network fetch in offline builds)",
    )
    ap.add_argument(
        "--license",
        default=None,
        help="Optional customer openqto-license.json to embed inside a branded commercial skill archive",
    )
    args = ap.parse_args()
    build_skill_zip(
        Path(args.out).resolve(),
        Path(args.cadkit_tgz).resolve() if args.cadkit_tgz else None,
        license_file=Path(args.license).resolve() if args.license else None,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
