"""Multi-discipline randomized evaluation & benchmark suite for OpenQTO.

Covers 7 engineering disciplines across 6 reproducible modules:
  1. eval_civil_structural.py  - Civil & Structural (DXF, PDF, IFC4, real-world corpus)
  2. eval_architectural_rtl.py - Architectural & Arabic RTL (DXF, PDF, scanned raster, corpus)
  3. eval_mep_hvac_plumbing.py - Mechanical/HVAC & Plumbing/Fire Fighting (DXF, PDF, IFC4, corpus)
  4. eval_electrical.py        - Electrical (flattened PDF, DXF, adversarial torture, optional holdout)
  5. eval_infra_facade.py      - Infrastructure, Site Works, Landscape & Facade (DXF, PDF, IFC4.3)
  6. eval_adversarial_stress.py - Adversarial, Security, Scale Stress & Output Surface Parity
"""

from __future__ import annotations

import sys
from pathlib import Path

ENGINE_ROOT: Path = Path(__file__).resolve().parents[2]


def ensure_engine_on_path() -> Path:
    """Ensures ENGINE_ROOT is first on sys.path so openqto imports cleanly from any CWD."""
    root_str = str(ENGINE_ROOT)
    if not sys.path or sys.path[0] != root_str:
        sys.path.insert(0, root_str)
    return ENGINE_ROOT


__all__ = ["ENGINE_ROOT", "ensure_engine_on_path"]
