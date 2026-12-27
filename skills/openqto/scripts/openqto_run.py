#!/usr/bin/env python3
"""Self-contained OpenQTO runner for Agent Skills (works offline in ChatGPT, Claude, Gemini, and local terminals)."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import platform
import sys
import tempfile
import zipfile
from pathlib import Path


def _detect_native_cadkit_slot() -> str | None:
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    if sys_name == "linux":
        if mach in ("x86_64", "amd64"):
            return "linux_x86_64"
        if mach in ("aarch64", "arm64"):
            return "linux_aarch64"
    return None


def _bootstrap_vendor_bundle(scripts_dir: Path) -> None:
    """Unpacks bundled openqto + ezdxf + pypdf + native Linux pycadkit & pypdfium2 once into temp dir offline."""
    vendor_pyz = scripts_dir / "openqto_vendor.pyz"
    if not vendor_pyz.exists():
        return

    os.environ.setdefault("OPENQTO_BUNDLED_SKILL", "1")
    digest = hashlib.sha256(vendor_pyz.read_bytes()).hexdigest()[:16]
    cache_dir = Path(tempfile.gettempdir()) / f"openqto_vendor_{digest}"
    marker = cache_dir / ".ready"
    if not marker.exists():
        cache_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(str(vendor_pyz), "r") as zf:
            zf.extractall(str(cache_dir))
        marker.write_text("ok", encoding="utf-8")

    slot = _detect_native_cadkit_slot()
    if slot:
        native_slot_dir = cache_dir / "_native_cadkit" / slot
        if (native_slot_dir / "cadkit").is_dir():
            native_str = str(native_slot_dir)
            if native_str not in sys.path:
                sys.path.insert(0, native_str)
        if importlib.util.find_spec("pypdfium2") is None:
            pdfium_slot_dir = cache_dir / "_native_pdfium" / slot
            if (pdfium_slot_dir / "pypdfium2").is_dir():
                pdfium_str = str(pdfium_slot_dir)
                if pdfium_str not in sys.path:
                    sys.path.insert(0, pdfium_str)

    cache_str = str(cache_dir)
    if cache_str not in sys.path:
        sys.path.insert(0, cache_str)


def main() -> int:
    scripts_dir = Path(__file__).resolve().parent
    os.environ.setdefault("OPENQTO_SKILL_DIR", str(scripts_dir.parent))
    wasm_runner = scripts_dir / "dwg2dxf.mjs"
    if wasm_runner.exists():
        os.environ.setdefault("OPENQTO_DWG_WASM_RUNNER", str(wasm_runner))

    _bootstrap_vendor_bundle(scripts_dir)

    from openqto.cli import main as cli_main

    return int(cli_main())


if __name__ == "__main__":
    sys.exit(main())
