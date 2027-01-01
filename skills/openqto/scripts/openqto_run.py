#!/usr/bin/env python3
"""Self-contained OpenQTO runner for Agent Skills (works offline in ChatGPT, Claude, Gemini, and local terminals)."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import platform
import shutil
import stat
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


def _is_owned_private_dir(path: Path) -> bool:
    """Checks that ``path`` is a real (non-symlink) directory owned by the current UID on POSIX."""
    try:
        if path.is_symlink() or not path.is_dir():
            return False
        if hasattr(os, "getuid"):
            st = path.lstat()
            if st.st_uid != os.getuid():
                return False
        return True
    except OSError:
        return False


def _prepare_private_vendor_dir(digest: str) -> Path:
    """Creates or validates a UID-scoped 0o700 private cache directory for the offline vendor bundle."""
    candidates: list[Path] = []
    try:
        candidates.append(Path.home() / ".cache" / "openqto" / f"vendor_{digest}")
    except Exception:
        pass
    if hasattr(os, "getuid"):
        candidates.append(Path(tempfile.gettempdir()) / f"openqto_vendor_{os.getuid()}_{digest}")
    else:
        candidates.append(Path(tempfile.gettempdir()) / f"openqto_vendor_{digest}")

    for cand in candidates:
        try:
            if cand.is_symlink():
                continue
            if cand.exists():
                if not _is_owned_private_dir(cand):
                    continue
                if hasattr(os, "getuid"):
                    try:
                        os.chmod(cand, 0o700)
                    except OSError:
                        pass
                return cand
            cand.mkdir(parents=True, mode=0o700, exist_ok=True)
            if not _is_owned_private_dir(cand):
                continue
            if hasattr(os, "getuid"):
                try:
                    os.chmod(cand, 0o700)
                except OSError:
                    pass
            return cand
        except OSError:
            continue

    uid_tag = str(os.getuid()) if hasattr(os, "getuid") else "user"
    return Path(tempfile.mkdtemp(prefix=f"openqto_vendor_{uid_tag}_{digest}_"))


def _safe_extract_vendor_zip(zf: zipfile.ZipFile, dest_dir: Path) -> None:
    """Extracts zip members strictly inside ``dest_dir``, blocking Zip Slip, absolute paths, and symlinks."""
    dest_real = dest_dir.resolve()
    for info in zf.infolist():
        name = info.filename
        if not name or name.startswith(("/", "\\")):
            raise ValueError(f"Unsafe absolute archive member rejected: {name!r}")
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise ValueError(f"Symlink archive member rejected: {name!r}")
        rel = Path(name)
        if rel.is_absolute() or (rel.parts and ":" in rel.parts[0]) or ".." in rel.parts:
            raise ValueError(f"Path traversal archive member rejected: {name!r}")

        target = (dest_real / rel).resolve()
        if not target.is_relative_to(dest_real):
            raise ValueError(f"Archive member escapes destination directory: {name!r}")

        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue

        if target == dest_real:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            raise ValueError(f"Refusing to overwrite symlink target: {target}")
        with zf.open(info, "r") as src_fh, target.open("wb") as dst_fh:
            shutil.copyfileobj(src_fh, dst_fh)
        if hasattr(os, "getuid") and (mode & 0o111):
            try:
                os.chmod(target, 0o700)
            except OSError:
                pass


def _is_trusted_ready_marker(cache_dir: Path, marker: Path) -> bool:
    """Verifies that ``cache_dir`` and ``.ready`` are non-symlink and owned by the current UID."""
    if not _is_owned_private_dir(cache_dir):
        return False
    try:
        if not marker.exists() or marker.is_symlink() or not marker.is_file():
            return False
        return not (hasattr(os, "getuid") and marker.lstat().st_uid != os.getuid())
    except OSError:
        return False


def _bootstrap_vendor_bundle(scripts_dir: Path) -> None:
    """Unpacks bundled openqto + ezdxf + pypdf + native Linux pycadkit & pypdfium2 once into a private 0o700 cache."""
    vendor_pyz = scripts_dir / "openqto_vendor.pyz"
    if not vendor_pyz.exists():
        return

    os.environ.setdefault("OPENQTO_BUNDLED_SKILL", "1")
    digest = hashlib.sha256(vendor_pyz.read_bytes()).hexdigest()[:16]
    cache_dir = _prepare_private_vendor_dir(digest)
    marker = cache_dir / ".ready"
    if not _is_trusted_ready_marker(cache_dir, marker):
        with zipfile.ZipFile(str(vendor_pyz), "r") as zf:
            _safe_extract_vendor_zip(zf, cache_dir)
        if marker.is_symlink():
            raise ValueError(f"Refusing to write symlink marker: {marker}")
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
