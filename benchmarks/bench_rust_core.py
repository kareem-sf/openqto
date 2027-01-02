"""Before/after benchmark comparing pure-Python vs Rust `openqto_core` on OpenQTO's top two hot paths:
1. Spatial index (`STRtree` linear scan vs Rust `rstar` bulk-loaded R*-tree)
2. ISO 32000-1 PDF content-stream tokenization (Python regex vs Rust zero-copy tokenizer on `EL-9100.pdf` or synthetic 1M-op stream)
"""

from __future__ import annotations

import argparse
import random
import sys
import time
import tracemalloc
from pathlib import Path

from pypdf import PdfReader

from openqto._rust_core import (
    HAS_RUST_CORE,
    RustSTRtree,
    rust_count_pdf_tokens,
    rust_tokenize_pdf_chunk_with_parens,
    rust_tokenize_pdf_stream,
)
from openqto.pdf_stream import _PDF_TOKEN_RE, _tokenize_pdf_chunk_with_parens


def _py_strtree_bench(boxes: list[tuple[float, float, float, float]], queries: list[tuple[float, float, float, float]]) -> tuple[float, int, list[list[int]]]:
    eps = 1e-9
    tracemalloc.start()
    t0 = time.perf_counter()
    results: list[list[int]] = []
    for qx0, qy0, qx1, qy1 in queries:
        hits = [
            idx
            for idx, (bx0, by0, bx1, by1) in enumerate(boxes)
            if bx1 >= qx0 - eps and bx0 <= qx1 + eps and by1 >= qy0 - eps and by0 <= qy1 + eps
        ]
        results.append(hits)
    elapsed = time.perf_counter() - t0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return elapsed, peak, results


def _rust_strtree_bench(boxes: list[tuple[float, float, float, float]], queries: list[tuple[float, float, float, float]]) -> tuple[float, float, int, list[list[int]]]:
    tracemalloc.start()
    t0 = time.perf_counter()
    tree = RustSTRtree(boxes)
    t_build = time.perf_counter() - t0
    t1 = time.perf_counter()
    results = tree.batch_query(queries, 1e-9)
    t_query = time.perf_counter() - t1
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return t_build, t_query, peak, results


def _load_pdf_streams(pdf_path: Path | None) -> tuple[str, list[bytes]]:
    if pdf_path is not None and pdf_path.is_file():
        reader = PdfReader(str(pdf_path))
        streams: list[bytes] = []
        for page in reader.pages:
            contents = page.get_contents()
            if contents is not None:
                data = contents.get_data()
                if data:
                    streams.append(data)
        if streams:
            return f"{pdf_path.name} ({sum(len(s) for s in streams) / (1024 * 1024):.2f} MB)", streams
    # Deterministic synthetic fallback (1M vector tokens)
    block = b"0.0 0.0 m 125.5 0.0 l 125.5 80.25 l 0.0 80.25 l h S (DB-01 (A)) Tj\n"
    return "synthetic_cad_stream (6.5 MB)", [block * 100_000]


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark pure-Python vs Rust openqto_core")
    parser.add_argument("--pdf", type=Path, default=None, help="Optional real PDF path (e.g. EL-9100.pdf)")
    parser.add_argument("--boxes", type=int, default=50_000, help="Number of AABBs for spatial index benchmark")
    parser.add_argument("--queries", type=int, default=500, help="Number of queries for spatial index benchmark")
    args = parser.parse_args()

    if not HAS_RUST_CORE:
        print("ERROR: _openqto_core Rust extension is not installed.", file=sys.stderr)
        return 1

    rng = random.Random(20270101)
    boxes = [
        (x := rng.uniform(0.0, 10_000.0), y := rng.uniform(0.0, 10_000.0), x + rng.uniform(1.0, 50.0), y + rng.uniform(1.0, 50.0))
        for _ in range(args.boxes)
    ]
    queries = [
        (x := rng.uniform(0.0, 10_000.0), y := rng.uniform(0.0, 10_000.0), x + rng.uniform(5.0, 100.0), y + rng.uniform(5.0, 100.0))
        for _ in range(args.queries)
    ]

    py_t, py_peak, py_res = _py_strtree_bench(boxes, queries)
    rs_build, rs_query, rs_peak, rs_res = _rust_strtree_bench(boxes, queries)
    rs_total = rs_build + rs_query
    assert py_res == rs_res, "STRtree parity mismatch!"

    print(f"=== 1. Spatial Index ({args.boxes:,} boxes, {args.queries:,} queries) ===")
    print(f"Pure-Python linear scan : {py_t * 1000:.2f} ms (traced peak {py_peak / 1024:.1f} KB)")
    print(f"Rust rstar (build+batch): {rs_total * 1000:.2f} ms (build {rs_build * 1000:.2f} ms, query {rs_query * 1000:.2f} ms, traced peak {rs_peak / 1024:.1f} KB)")
    print(f"Speedup (total)         : {py_t / max(rs_total, 1e-9):.1f}x | Query-only speedup: {py_t / max(rs_query, 1e-9):.1f}x | Parity delta: 0.00%")

    label, streams = _load_pdf_streams(args.pdf)
    t0 = time.perf_counter()
    py_tok_count = 0
    for s in streams:
        if b"(" in s:
            pos = 0
            n = len(s)
            while pos < n:
                toks, pos = _tokenize_pdf_chunk_with_parens(s, pos, min(n, pos + 32_768))
                py_tok_count += len(toks)
        else:
            py_tok_count += len(_PDF_TOKEN_RE.findall(s))
    py_pdf_t = time.perf_counter() - t0

    t1 = time.perf_counter()
    rs_tok_count = 0
    for s in streams:
        pos = 0
        n = len(s)
        while pos < n:
            toks, pos = rust_tokenize_pdf_chunk_with_parens(s, pos, min(n, pos + 32_768))
            rs_tok_count += len(toks)
    rs_pdf_t = time.perf_counter() - t1

    t2 = time.perf_counter()
    rs_zero_alloc_count = sum(rust_count_pdf_tokens(s) for s in streams)
    rs_scan_t = time.perf_counter() - t2

    # Spot-check byte-exact token equality on first 64 KB of first stream
    sample_slice = streams[0][:65_536]
    py_sample = _tokenize_pdf_chunk_with_parens(sample_slice, 0, len(sample_slice))[0]
    rs_sample = rust_tokenize_pdf_stream(sample_slice)
    assert py_sample == rs_sample, "PDF tokenizer parity mismatch!"
    assert py_tok_count == rs_tok_count == rs_zero_alloc_count, (
        f"Token count mismatch: py={py_tok_count}, rs={rs_tok_count}, scan={rs_zero_alloc_count}"
    )

    print(f"\n=== 2. PDF Content-Stream Tokenization ({label}, {py_tok_count:,} tokens) ===")
    print(f"Pure-Python regex/paren : {py_pdf_t * 1000:.2f} ms")
    print(f"Rust PyBytes chunks     : {rs_pdf_t * 1000:.2f} ms ({py_pdf_t / max(rs_pdf_t, 1e-9):.2f}x speedup)")
    print(f"Rust zero-alloc scan    : {rs_scan_t * 1000:.2f} ms ({py_pdf_t / max(rs_scan_t, 1e-9):.1f}x speedup)")
    print("Parity delta            : 0.00% (exact token count & byte-for-byte slice match)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
