"""Unified CAD (DWG/DXF), BIM (IFC), and PDF adapters with lazy format loading."""

from __future__ import annotations

from typing import Any

from .base import BaseQTOAdapter, compute_sha256, create_adapter

__all__ = ["BaseQTOAdapter", "DXFAdapter", "IFCAdapter", "PDFAdapter", "compute_sha256", "create_adapter"]


def __getattr__(name: str) -> Any:
    if name == "DXFAdapter":
        from .dxf_adapter import DXFAdapter

        return DXFAdapter
    if name == "IFCAdapter":
        from .ifc_adapter import IFCAdapter

        return IFCAdapter
    if name == "PDFAdapter":
        from .pdf_adapter import PDFAdapter

        return PDFAdapter
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
