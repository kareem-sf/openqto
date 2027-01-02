"""Optional native Rust kernel bridge (`_openqto_core`) with automatic pure-Python fallback.

Set ``OPENQTO_DISABLE_RUST=1`` to force the verified pure-Python path for parity testing
or isolated sandboxes.
"""

from __future__ import annotations

import os
from typing import Any

_DISABLE_RUST = os.environ.get("OPENQTO_DISABLE_RUST", "").strip().lower() in ("1", "true", "yes")

HAS_RUST_CORE = False
RustSTRtree: Any = None
rust_tokenize_pdf_chunk_with_parens: Any = None
rust_tokenize_pdf_stream: Any = None
rust_count_pdf_tokens: Any = None

if not _DISABLE_RUST:
    try:
        import _openqto_core  # type: ignore[import-not-found]

        RustSTRtree = _openqto_core.RustSTRtree
        rust_tokenize_pdf_chunk_with_parens = _openqto_core.tokenize_pdf_chunk_with_parens
        rust_tokenize_pdf_stream = _openqto_core.tokenize_pdf_stream
        rust_count_pdf_tokens = _openqto_core.count_pdf_tokens
        HAS_RUST_CORE = True
    except ImportError:
        HAS_RUST_CORE = False

__all__ = [
    "HAS_RUST_CORE",
    "RustSTRtree",
    "rust_count_pdf_tokens",
    "rust_tokenize_pdf_chunk_with_parens",
    "rust_tokenize_pdf_stream",
]
