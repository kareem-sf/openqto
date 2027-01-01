#![forbid(unsafe_code)]

//! Pure-Rust deterministic compute kernel for OpenQTO.
//!
//! Provides:
//! - [`spatial::SpatialIndex`]: Bulk-loaded `rstar` R*-tree AABB index with exact
//!   parity to OpenQTO's `STRtree` tolerance semantics (`eps = 1e-9`).
//! - [`pdf_tokens`]: Zero-copy ISO 32000-1 PDF content-stream tokenizer with exact
//!   byte-for-byte parity to `openqto.pdf_stream._iter_token_chunks`.

pub mod pdf_tokens;
pub mod spatial;
