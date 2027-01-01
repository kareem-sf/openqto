//! Thin PyO3 `abi3-py310` Python bindings for `openqto_core`.
//!
//! Zero hand-written `unsafe` code; all algorithmic logic lives in `#![forbid(unsafe_code)]`
//! `openqto_core`. Heavy bulk-load, batch query, and stream scanning release the Python GIL.

use openqto_core::pdf_tokens::{
    count_pdf_tokens as core_count_pdf_tokens, tokenize_pdf_chunk_ranges,
    tokenize_pdf_stream_ranges,
};
use openqto_core::spatial::{DEFAULT_EPS, SpatialIndex};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

/// Bulk-loaded `rstar` R*-tree exposed to Python with exact `openqto._geom_compat.STRtree` semantics.
#[pyclass]
struct RustSTRtree {
    inner: SpatialIndex,
}

#[pymethods]
impl RustSTRtree {
    #[new]
    fn new(py: Python<'_>, boxes: Vec<(f64, f64, f64, f64)>) -> Self {
        let inner = py.detach(|| SpatialIndex::from_boxes(&boxes));
        Self { inner }
    }

    #[pyo3(signature = (minx, miny, maxx, maxy, eps = DEFAULT_EPS))]
    fn query(&self, minx: f64, miny: f64, maxx: f64, maxy: f64, eps: f64) -> Vec<usize> {
        self.inner.query(minx, miny, maxx, maxy, eps)
    }

    #[pyo3(signature = (queries, eps = DEFAULT_EPS))]
    fn batch_query(
        &self,
        py: Python<'_>,
        queries: Vec<(f64, f64, f64, f64)>,
        eps: f64,
    ) -> Vec<Vec<usize>> {
        py.detach(|| self.inner.batch_query(&queries, eps))
    }

    fn __len__(&self) -> usize {
        self.inner.len()
    }
}

/// Tokenizes a PDF content stream chunk starting at `start` up to at least `end_target`.
///
/// Exact byte-for-byte parity with `openqto.pdf_stream._tokenize_pdf_chunk_with_parens`.
#[pyfunction]
fn tokenize_pdf_chunk_with_parens(
    py: Python<'_>,
    raw_bytes: &[u8],
    start: usize,
    end_target: usize,
) -> (Vec<Py<PyBytes>>, usize) {
    let (ranges, next_pos) = py.detach(|| tokenize_pdf_chunk_ranges(raw_bytes, start, end_target));
    let mut out = Vec::with_capacity(ranges.len());
    for (s, e) in ranges {
        out.push(PyBytes::new(py, &raw_bytes[s..e]).unbind());
    }
    (out, next_pos)
}

/// Tokenizes an entire PDF content stream into a list of Python `bytes` tokens.
#[pyfunction]
fn tokenize_pdf_stream(py: Python<'_>, raw_bytes: &[u8]) -> Vec<Py<PyBytes>> {
    let ranges = py.detach(|| tokenize_pdf_stream_ranges(raw_bytes));
    let mut out = Vec::with_capacity(ranges.len());
    for (s, e) in ranges {
        out.push(PyBytes::new(py, &raw_bytes[s..e]).unbind());
    }
    out
}

/// Counts tokens in a PDF content stream entirely in Rust (O(1) memory, zero Python allocation).
#[pyfunction]
fn count_pdf_tokens(py: Python<'_>, raw_bytes: &[u8]) -> usize {
    py.detach(|| core_count_pdf_tokens(raw_bytes))
}

#[pymodule]
fn _openqto_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<RustSTRtree>()?;
    m.add_function(wrap_pyfunction!(tokenize_pdf_chunk_with_parens, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize_pdf_stream, m)?)?;
    m.add_function(wrap_pyfunction!(count_pdf_tokens, m)?)?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    Ok(())
}
