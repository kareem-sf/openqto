//! Zero-copy ISO 32000-1 PDF content-stream tokenizer with exact parity to `openqto.pdf_stream`.

/// Returns `true` for ASCII whitespace matching Python `re` `\s` on `bytes`:
/// `[ \t\n\r\x0b\x0c]`.
#[inline]
const fn is_py_bytes_ws(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c)
}

/// Returns `true` for PDF delimiter or whitespace bytes excluded from `/Name` tokens.
#[inline]
const fn is_name_stop(b: u8) -> bool {
    is_py_bytes_ws(b)
        || matches!(
            b,
            b'[' | b']' | b'<' | b'>' | b'(' | b')' | b'{' | b'}' | b'/' | b'%'
        )
}

/// Returns `true` for operator/keyword bytes matching `[A-Za-z*'"]`.
#[inline]
const fn is_op_byte(b: u8) -> bool {
    b.is_ascii_alphabetic() || matches!(b, b'*' | b'\'' | b'"')
}

/// Advances past an ISO 32000-1 PDF literal string `(...)` starting at `start` (`data[start] == b'('`),
/// handling `\` escapes and balanced nested parentheses identically to `_skip_pdf_literal_string`.
#[inline]
#[must_use]
pub fn skip_pdf_literal_string(data: &[u8], start: usize) -> usize {
    let n = data.len();
    let mut pos = start.saturating_add(1).min(n);
    let mut depth: usize = 1;
    while pos < n && depth > 0 {
        let b = data[pos];
        if b == b'\\' {
            pos = (pos + 2).min(n);
            continue;
        }
        if b == b'(' {
            depth += 1;
        } else if b == b')' {
            depth -= 1;
        }
        pos += 1;
    }
    pos
}

/// Scans a single PDF token starting at or after `pos`, returning `Some((tok_start, tok_end))`.
#[inline]
fn next_token_range(data: &[u8], mut pos: usize) -> Option<(usize, usize)> {
    let n = data.len();
    while pos < n {
        let b = data[pos];

        // Fast-path: ASCII digits (~85-90% of CAD vector tokens start with 0..9).
        if b.is_ascii_digit() {
            let start = pos;
            pos += 1;
            while pos < n && data[pos].is_ascii_digit() {
                pos += 1;
            }
            if pos < n && data[pos] == b'.' {
                pos += 1;
                while pos < n && data[pos].is_ascii_digit() {
                    pos += 1;
                }
            }
            return Some((start, pos));
        }

        // Fast-path: whitespace.
        if is_py_bytes_ws(b) {
            pos += 1;
            continue;
        }

        // Fast-path: operators / keywords `[A-Za-z*'"]+`.
        if is_op_byte(b) {
            let start = pos;
            pos += 1;
            while pos < n && is_op_byte(data[pos]) {
                pos += 1;
            }
            return Some((start, pos));
        }

        // Signed or leading-dot numbers `[+-]?(?:\d+(?:\.\d*)?|\.\d+)`.
        if b == b'+' || b == b'-' {
            if pos + 1 < n {
                let b1 = data[pos + 1];
                if b1.is_ascii_digit() {
                    let start = pos;
                    pos += 2;
                    while pos < n && data[pos].is_ascii_digit() {
                        pos += 1;
                    }
                    if pos < n && data[pos] == b'.' {
                        pos += 1;
                        while pos < n && data[pos].is_ascii_digit() {
                            pos += 1;
                        }
                    }
                    return Some((start, pos));
                }
                if b1 == b'.' && pos + 2 < n && data[pos + 2].is_ascii_digit() {
                    let start = pos;
                    pos += 3;
                    while pos < n && data[pos].is_ascii_digit() {
                        pos += 1;
                    }
                    return Some((start, pos));
                }
            }
            pos += 1;
            continue;
        }

        if b == b'.' {
            if pos + 1 < n && data[pos + 1].is_ascii_digit() {
                let start = pos;
                pos += 2;
                while pos < n && data[pos].is_ascii_digit() {
                    pos += 1;
                }
                return Some((start, pos));
            }
            pos += 1;
            continue;
        }

        // Name `/[^\s\[\]<>(){}/%]+`.
        if b == b'/' {
            let start = pos;
            let mut end = pos + 1;
            while end < n && !is_name_stop(data[end]) {
                end += 1;
            }
            if end > start + 1 {
                return Some((start, end));
            }
            pos += 1;
            continue;
        }

        // Literal string `(...)` with balanced nesting and escapes.
        if b == b'(' {
            let end = skip_pdf_literal_string(data, pos);
            return Some((pos, end));
        }

        // Array delimiters `[` or `]`.
        if b == b'[' || b == b']' {
            return Some((pos, pos + 1));
        }

        // Dictionary `<<` or hex string `<[0-9A-Fa-f\s]*>`.
        if b == b'<' {
            if pos + 1 < n && data[pos + 1] == b'<' {
                return Some((pos, pos + 2));
            }
            let mut end = pos + 1;
            while end < n && (data[end].is_ascii_hexdigit() || is_py_bytes_ws(data[end])) {
                end += 1;
            }
            if end < n && data[end] == b'>' {
                return Some((pos, end + 1));
            }
            pos += 1;
            continue;
        }

        // Dictionary close `>>`.
        if b == b'>' {
            if pos + 1 < n && data[pos + 1] == b'>' {
                return Some((pos, pos + 2));
            }
            pos += 1;
            continue;
        }

        // Comment `%[^\r\n]*`.
        if b == b'%' {
            let start = pos;
            pos += 1;
            while pos < n && data[pos] != b'\r' && data[pos] != b'\n' {
                pos += 1;
            }
            return Some((start, pos));
        }

        // Unmatched byte: skip identically to regex search.
        pos += 1;
    }
    None
}

/// Tokenizes `data` from `start` up to at least `end_target`, returning `(ranges, next_pos)`.
///
/// Exact byte-for-byte parity with `openqto.pdf_stream._tokenize_pdf_chunk_with_parens`.
#[must_use]
pub fn tokenize_pdf_chunk_ranges(
    data: &[u8],
    start: usize,
    end_target: usize,
) -> (Vec<(usize, usize)>, usize) {
    let n = data.len();
    if start >= n {
        return (Vec::new(), n);
    }
    let span = end_target.min(n).saturating_sub(start);
    let mut ranges = Vec::with_capacity((span / 5).max(16));
    let mut pos = start;
    while pos < n {
        match next_token_range(data, pos) {
            Some((ts, te)) => {
                ranges.push((ts, te));
                pos = te;
                if pos >= end_target {
                    break;
                }
            }
            None => {
                pos = n;
                break;
            }
        }
    }
    (ranges, pos)
}

/// Tokenizes an entire PDF content stream into zero-copy `(start, end)` byte ranges.
#[must_use]
pub fn tokenize_pdf_stream_ranges(data: &[u8]) -> Vec<(usize, usize)> {
    tokenize_pdf_chunk_ranges(data, 0, data.len()).0
}

/// Tokenizes an entire PDF content stream into zero-copy byte slices.
#[must_use]
pub fn tokenize_pdf_stream(data: &[u8]) -> Vec<&[u8]> {
    tokenize_pdf_stream_ranges(data)
        .into_iter()
        .map(|(s, e)| &data[s..e])
        .collect()
}

/// Counts PDF tokens in `data` with O(1) memory (zero heap allocation).
#[must_use]
pub fn count_pdf_tokens(data: &[u8]) -> usize {
    let n = data.len();
    let mut pos = 0;
    let mut count = 0;
    while pos < n {
        match next_token_range(data, pos) {
            Some((_ts, te)) => {
                count += 1;
                pos = te;
            }
            None => break,
        }
    }
    count
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tokenizes_cad_stream_and_nested_strings() {
        let stream = b"q 1 0 0 1 12.5 -0.25 cm /OC /L1 BDC\n\
            (Panel (A) \\) B) Tj <4865 6c6c6f> Tj\n\
            << /Type /XObject >> [10 -20 .5 +3.] 0 d\n\
            0 0 m 100 0 l 100 50 l h S % comment line\n\
            EMC Q";
        let toks = tokenize_pdf_stream(stream);
        let expected: Vec<&[u8]> = vec![
            b"q",
            b"1",
            b"0",
            b"0",
            b"1",
            b"12.5",
            b"-0.25",
            b"cm",
            b"/OC",
            b"/L1",
            b"BDC",
            b"(Panel (A) \\) B)",
            b"Tj",
            b"<4865 6c6c6f>",
            b"Tj",
            b"<<",
            b"/Type",
            b"/XObject",
            b">>",
            b"[",
            b"10",
            b"-20",
            b".5",
            b"+3.",
            b"]",
            b"0",
            b"d",
            b"0",
            b"0",
            b"m",
            b"100",
            b"0",
            b"l",
            b"100",
            b"50",
            b"l",
            b"h",
            b"S",
            b"% comment line",
            b"EMC",
            b"Q",
        ];
        assert_eq!(toks, expected);
    }

    #[test]
    fn handles_chunked_boundaries_and_dangling_escapes() {
        let stream = b"10 20 m (unterminated\\";
        let (ranges, next_pos) = tokenize_pdf_chunk_ranges(stream, 0, stream.len());
        let toks: Vec<&[u8]> = ranges.into_iter().map(|(s, e)| &stream[s..e]).collect();
        assert_eq!(
            toks,
            vec![&b"10"[..], &b"20"[..], &b"m"[..], &b"(unterminated\\"[..]]
        );
        assert_eq!(next_pos, stream.len());
        assert_eq!(count_pdf_tokens(stream), 4);
    }

    #[test]
    fn skip_literal_string_saturates_on_usize_max() {
        let stream = b"(abc)";
        assert_eq!(skip_pdf_literal_string(stream, usize::MAX), stream.len());
        assert_eq!(skip_pdf_literal_string(b"", usize::MAX), 0);
    }
}
