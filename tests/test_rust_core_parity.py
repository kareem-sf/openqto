"""Parity tests verifying 0.00% numerical, index, and token delta between `openqto_core` (Rust) and pure Python."""

from __future__ import annotations

import random

import pytest

from openqto._rust_core import (
    HAS_RUST_CORE,
    RustSTRtree,
    rust_count_pdf_tokens,
    rust_tokenize_pdf_chunk_with_parens,
    rust_tokenize_pdf_stream,
)
from openqto.pdf_stream import _PDF_TOKEN_RE, _tokenize_pdf_chunk_with_parens


def _py_linear_strtree_query(
    boxes: list[tuple[float, float, float, float]],
    q: tuple[float, float, float, float],
    eps: float = 1e-9,
) -> list[int]:
    qx0, qy0, qx1, qy1 = q
    hits: list[int] = []
    for idx, (bx0, by0, bx1, by1) in enumerate(boxes):
        if bx1 >= qx0 - eps and bx0 <= qx1 + eps and by1 >= qy0 - eps and by0 <= qy1 + eps:
            hits.append(idx)
    return hits


def _py_tokenize_all(raw_bytes: bytes) -> list[bytes]:
    if b"(" in raw_bytes:
        toks, _ = _tokenize_pdf_chunk_with_parens(raw_bytes, 0, len(raw_bytes))
        return toks
    return _PDF_TOKEN_RE.findall(raw_bytes)


@pytest.mark.skipif(not HAS_RUST_CORE, reason="optional _openqto_core Rust extension not built")
def test_rust_strtree_exact_parity_with_pure_python() -> None:
    rng = random.Random(20270101)
    boxes: list[tuple[float, float, float, float]] = []
    for i in range(1500):
        if i % 37 == 0:
            boxes.append((float("inf"), float("inf"), float("-inf"), float("-inf")))
        elif i % 19 == 0:
            # UTM-scale coordinates
            x = 500_000.0 + rng.uniform(0.0, 200.0)
            y = 3_300_000.0 + rng.uniform(0.0, 200.0)
            boxes.append((x, y, x + rng.uniform(0.1, 15.0), y + rng.uniform(0.1, 15.0)))
        else:
            x = rng.uniform(-500.0, 500.0)
            y = rng.uniform(-500.0, 500.0)
            boxes.append((x, y, x + rng.uniform(0.0, 25.0), y + rng.uniform(0.0, 25.0)))
    # Boundary eps=1e-9 edge cases
    boxes.append((0.0, 0.0, 10.0, 10.0))
    boxes.append((10.0 + 5e-10, 0.0, 20.0, 10.0))
    boxes.append((10.0 + 5e-6, 0.0, 20.0, 10.0))

    tree = RustSTRtree(boxes)
    assert len(tree) == len(boxes)

    queries = [
        (0.0, 0.0, 10.0, 10.0),
        (500_050.0, 3_300_050.0, 500_120.0, 3_300_120.0),
        *[
            (
                x := rng.uniform(-500.0, 500.0),
                y := rng.uniform(-500.0, 500.0),
                x + rng.uniform(0.5, 40.0),
                y + rng.uniform(0.5, 40.0),
            )
            for _ in range(100)
        ],
    ]
    batch_hits = tree.batch_query(queries, 1e-9)
    assert len(batch_hits) == len(queries)

    for q, b_hit in zip(queries, batch_hits, strict=True):
        expected = _py_linear_strtree_query(boxes, q, 1e-9)
        assert tree.query(*q, 1e-9) == expected
        assert b_hit == expected


@pytest.mark.skipif(not HAS_RUST_CORE, reason="optional _openqto_core Rust extension not built")
@pytest.mark.parametrize(
    "sample",
    [
        b"q 1 0 0 1 12.5 -0.25 cm /OC /L1 BDC\n"
        b"(Panel (A) \\) B) Tj <4865 6c6c6f> Tj\n"
        b"<< /Type /XObject >> [10 -20 .5 +3.] 0 d\n"
        b"0 0 m 100 0 l 100 50 l h S % comment line\n"
        b"EMC Q",
        b"0 0 m 10.5 20.25 l -3.5 +.75 .25 0.0 c f* W* n",
        b"/ /Name1 /Name_2 <<>> <AABB CC 01> <nothex> + - . (esc \\( \\) \\\\) Tj",
        b"10 20 m (unterminated\\",
        b"% only comment without newline",
        b"",
    ],
)
def test_rust_pdf_tokenizer_exact_parity_with_pure_python(sample: bytes) -> None:
    expected = _py_tokenize_all(sample)
    actual = rust_tokenize_pdf_stream(sample)
    assert actual == expected
    assert rust_count_pdf_tokens(sample) == len(expected)

    # Chunked streaming parity
    chunked: list[bytes] = []
    pos = 0
    while pos < len(sample):
        toks, next_pos = rust_tokenize_pdf_chunk_with_parens(sample, pos, min(len(sample), pos + 17))
        chunked.extend(toks)
        assert next_pos > pos or pos == len(sample)
        pos = next_pos
    assert chunked == expected


@pytest.mark.skipif(not HAS_RUST_CORE, reason="optional _openqto_core Rust extension not built")
def test_rust_pdf_tokenizer_seeded_byte_fuzz_parity() -> None:
    """Seeded 500-case adversarial byte-fuzz parity check against pure Python."""
    rng = random.Random(20270102)
    alphabet = (
        b"0123456789.-+/%()<>[]\\*'\" \t\r\n\x0b\x0c"
        b"abcdefABCDEFqQmMlLcChHSfWnTjBTETBDCEMC"
        b"\x00\x7f\x80\xff"
    )
    for _ in range(500):
        length = rng.randint(0, 128)
        sample = bytes(rng.choices(alphabet, k=length))
        expected = _py_tokenize_all(sample)
        assert rust_tokenize_pdf_stream(sample) == expected
        assert rust_count_pdf_tokens(sample) == len(expected)

        step = rng.randint(1, 29)
        chunked: list[bytes] = []
        pos = 0
        while pos < len(sample):
            toks, next_pos = rust_tokenize_pdf_chunk_with_parens(
                sample, pos, min(len(sample), pos + step)
            )
            chunked.extend(toks)
            assert next_pos > pos
            pos = next_pos
        assert chunked == expected
