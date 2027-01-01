"""Abstract base port and factory for unified QTO CAD/BIM adapters."""

from __future__ import annotations

import hashlib
import os
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Sequence
from pathlib import Path

from ..models import CanonicalInspection


def compute_sha256(paths: Sequence[Path]) -> str:
    """Computes a deterministic combined SHA-256 digest across one or more source files."""
    h = hashlib.sha256()
    for p in sorted(Path(x).resolve() for x in paths):
        h.update(p.name.encode("utf-8"))
        with p.open("rb") as f:
            while chunk := f.read(1024 * 1024):
                h.update(chunk)
    return h.hexdigest()


def resolve_private_cache_dir(cache_dir: Path | None = None, subdir: str = "geom") -> Path | None:
    """Returns a verified, user-owned 0o700 cache directory or None if unsafe."""
    uid = os.getuid() if hasattr(os, "getuid") else None

    def _ensure_safe_dir(path: Path) -> bool:
        try:
            if path.is_symlink():
                return False
            if not path.exists():
                path.mkdir(mode=0o700, parents=True, exist_ok=True)
            if path.is_symlink() or not path.is_dir():
                return False
            st = path.stat()
            if uid is not None and st.st_uid != uid:
                return False
            if uid is not None:
                os.chmod(path, 0o700)
            return True
        except OSError:
            return False

    if cache_dir is not None:
        raw_base = Path(cache_dir)
        if raw_base.is_symlink():
            return None
        base = raw_base.resolve()
        if not _ensure_safe_dir(base):
            return None
        if subdir:
            target = base / subdir
            return target if _ensure_safe_dir(target) else None
        return base

    root_name = f"openqto_cache_{uid}" if uid is not None else "openqto_cache_user"
    base = Path(tempfile.gettempdir()) / root_name
    if not _ensure_safe_dir(base):
        return None
    if subdir:
        target = base / subdir
        return target if _ensure_safe_dir(target) else None
    return base


class BaseQTOAdapter(ABC):
    """Unified port implemented by both DXFAdapter and IFCAdapter."""

    @abstractmethod
    def inspect(self) -> CanonicalInspection:
        """Runs deterministic pre-flight inspection, defect analysis, and intelligence extraction."""


def create_adapter(paths: Sequence[str | Path], cache_dir: Path | None = None) -> BaseQTOAdapter:
    """Routes input file(s) to DXFAdapter, IFCAdapter, or PDFAdapter lazily based on extension."""
    resolved = [Path(p).resolve() for p in paths]
    if not resolved:
        raise ValueError("At least one input CAD/BIM/PDF file path is required.")
    for p in resolved:
        if not p.exists():
            raise FileNotFoundError(f"Source file not found: {p}")

    exts = {p.suffix.lower() for p in resolved}
    if exts <= {".ifc"}:
        from .ifc_adapter import IFCAdapter

        return IFCAdapter(resolved, cache_dir=cache_dir)
    if exts <= {".pdf"}:
        from .pdf_adapter import PDFAdapter

        return PDFAdapter(resolved, cache_dir=cache_dir)
    if len(resolved) == 1 and exts <= {".dwg", ".dxf"}:
        from .dxf_adapter import DXFAdapter

        return DXFAdapter(resolved[0], cache_dir=cache_dir)
    raise ValueError(
        f"Unsupported input combination: {[p.name for p in resolved]}. "
        "Provide a single .dwg/.dxf file, one or more .ifc files, or one or more .pdf files."
    )
