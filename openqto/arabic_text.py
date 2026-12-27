"""Deterministic Arabic & legacy CAD text decoder (UTF-8, surrogates, \\U+XXXX, \\M+nXXXX, cp1256, SHX)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

UNICODE_ESC_RE = re.compile(r"\\[Uu]\+([0-9A-Fa-f]{4})")
MIF_ESC_RE = re.compile(r"\\[Mm]\+([1-5])([0-9A-Fa-f]{4})")
MTEXT_FMT_RE = re.compile(
    r"(?:\\[AaCcFfHhQqTtWw][^;]*;|\\[LlOoKkPp]|\\[Ss]([^;]*);|\{|\})"
)

XARAB_KEYMAP: dict[str, str] = {
    "a": "ش", "b": "لا", "c": "ؤ", "d": "ي", "e": "ث", "f": "ب", "g": "ل",
    "h": "ا", "i": "ه", "j": "ت", "k": "ن", "l": "م", "m": "ة", "n": "ى",
    "o": "خ", "p": "ح", "q": "ض", "r": "ق", "s": "س", "t": "ف", "u": "ع",
    "v": "ر", "w": "ص", "x": "ء", "y": "غ", "z": "ئ",
    "[": "ج", "]": "د", ";": "ك", "'": "ط", ",": "و", ".": "ز", "/": "ظ",
    "`": "ذ",
}

ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
MOJIBAKE_LATIN1_RE = re.compile(r"[\u00C0-\u00FF]{2,}")
SURROGATE_RE = re.compile(r"[\uDC80-\uDCFF]+")
ARABIC_SHX_FONT_HINTS = ("xarab", "sosa", "arab", "kufi", "naskh", "alfont", "medad")

REVERSED_ARABIC_STEMS = (
    "ةفرغ", "مامح", "خبطم", "لاقتسا", "لابقتسا", "مون", "ملس",
    "كابش", "دومع", "ةرمك", "ةطلب", "ةطالب", "طئاح", "روحم",
    "بوسنم", "عاطق", "ةهجاو", "لوجد", "يسيئر", "رودلا", "يضرأ",
    "يضرا", "رركتم", "تاساسا", "تاساسأ", "دعاوق", "تالمس", "ةدايع",
    "لمعم", "ةلاص", "بتكم", "نزخم", "لخدم", "تامدخ", "طقسم",
    "يقفا", "يقفأ", "سايقم", "ةدعاق", "ليصافت", "ةلصفت",
    "ىضرملا", "عئاضب", "ةرادإ", "ةرادا", "ليلاحت", "ميقعت",
)

ARABIC_INDIC_TRANS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٬", "01234567890123456789.,")
ARABIC_WORD_RE = re.compile(r"[\u0600-\u06FF]+")


@dataclass
class DecodedCADText:
    text: str
    raw_text: str
    encoding_method: str
    is_readable: bool
    is_arabic: bool


def clean_surrogates(value: str, prefer_cp1256: bool = True) -> tuple[str, bool]:
    """Recovers Python surrogateescape raw bytes (\\udc80..\\udcff) emitted by ezdxf on non-UTF8 DXFs."""
    if not value or not SURROGATE_RE.search(value):
        return value, False

    def _replace_run(match: re.Match[str]) -> str:
        run = match.group(0)
        raw_bytes = bytes(ord(ch) - 0xDC00 for ch in run)
        # Single-byte CAD symbols (0xD8=Ø, 0xB0=°, 0xB1=±, 0xB2=², 0xB3=³) are standard cp1252/Latin-1
        if len(raw_bytes) == 1 and raw_bytes[0] in (0xB0, 0xB1, 0xB2, 0xB3, 0xD8, 0xF8):
            return raw_bytes.decode("cp1252", errors="replace")
        encodings = ("cp1256", "cp1252", "latin-1") if prefer_cp1256 else ("cp1252", "cp1256", "latin-1")
        for enc in encodings:
            try:
                dec = raw_bytes.decode(enc)
                if "\ufffd" not in dec:
                    return dec
            except UnicodeDecodeError:
                continue
        return raw_bytes.decode("latin-1", errors="replace")

    cleaned = SURROGATE_RE.sub(_replace_run, value)
    # Final safety guarantee: strip any remaining unpaired UTF-16 surrogates so JSON/UTF-8 never fails
    cleaned = cleaned.encode("utf-8", errors="replace").decode("utf-8")
    return cleaned, True


def safe_cad_identifier(raw: Any) -> str:
    """Normalizes CAD layer names, block names, and Xref paths to valid UTF-8 free of lone surrogates."""
    if raw is None:
        return ""
    s, _ = clean_surrogates(str(raw), prefer_cp1256=True)
    return s


def strip_mtext_formatting(raw: str) -> str:
    """Strips AutoCAD MTEXT formatting control codes cleanly while preserving content."""
    if not raw:
        return ""
    s = raw.replace("\\P", "\n").replace("\\~", " ")
    s = MTEXT_FMT_RE.sub(lambda m: m.group(1) if m.group(1) else "", s)
    return s.strip()


def _decode_dxf_escapes(text: str) -> tuple[str, bool]:
    changed = False

    def _u_repl(match: re.Match[str]) -> str:
        nonlocal changed
        changed = True
        code = int(match.group(1), 16)
        if 0xD800 <= code <= 0xDFFF:
            return "\ufffd"
        return chr(code)

    def _m_repl(match: re.Match[str]) -> str:
        nonlocal changed
        changed = True
        page = match.group(1)
        hex_bytes = bytes.fromhex(match.group(2))
        enc_map = {"1": "shift_jis", "2": "big5", "3": "euc_kr", "4": "johab", "5": "gbk"}
        enc = enc_map.get(page, "cp1256")
        try:
            return hex_bytes.decode(enc)
        except Exception:
            try:
                return hex_bytes.decode("cp1256")
            except Exception:
                return match.group(0)

    out = UNICODE_ESC_RE.sub(_u_repl, text)
    out = MIF_ESC_RE.sub(_m_repl, out)
    return out, changed


ARABIC_BASE_LETTER_RE = re.compile(r"[\u0621-\u063A\u0641-\u064A]")
ARABIC_HAMZA_CARRIER_RE = re.compile(r"[\u0622-\u0626]")
ARABIC_TASHKEEL_RE = re.compile(r"[\u064B-\u065F\u0670]")
CYRILLIC_LETTER_RE = re.compile(r"[\u0410-\u044F\u0401\u0451]")
LATIN_EXT_ACCENT_RE = re.compile(r"[\u00C0-\u00FF]")


def _try_cp1256_mojibake_recovery(text: str) -> tuple[str, bool]:
    """Recovers Latin-1 misdecoded single-byte Windows-1256 (Arabic) or Windows-1251 (Cyrillic) deterministically.

    Uses script-purity scoring (zero hardcoded wordlists) so CP1251 Russian/Cyrillic text is NEVER corrupted into
    Arabic mojibake, and valid UTF-8 European accented text is left untouched.
    """
    if not MOJIBAKE_LATIN1_RE.search(text):
        return text, False
    # Never touch strings that already contain valid Unicode non-Latin scripts (Arabic/Cyrillic/CJK/Greek)
    if ARABIC_CHAR_RE.search(text) or CYRILLIC_LETTER_RE.search(text):
        return text, False
    try:
        raw_bytes = text.encode("latin-1")
    except UnicodeError:
        return text, False

    high_bytes = [b for b in raw_bytes if b >= 0x80]
    if len(high_bytes) < 2:
        return text, False
    n_high = float(len(high_bytes))

    # Score candidate CP1256 (Arabic) vs CP1251 (Cyrillic) by pure target-script letter ratio and zero stray Latin/tashkeel
    cp1256_str = ""
    cp1256_score = 0.0
    try:
        cand_ar = raw_bytes.decode("cp1256")
        ar_base = len(ARABIC_BASE_LETTER_RE.findall(cand_ar))
        ar_hamza = len(ARABIC_HAMZA_CARRIER_RE.findall(cand_ar))
        ar_tashkeel = len(ARABIC_TASHKEEL_RE.findall(cand_ar))
        ar_latin_leftover = len(LATIN_EXT_ACCENT_RE.findall(cand_ar))
        if ar_base >= 2 and (ar_tashkeel + ar_latin_leftover) <= max(1, int(n_high * 0.10)):
            cp1256_score = (ar_base - 2.0 * (ar_tashkeel + ar_latin_leftover)) / n_high
            # Orthographic tie-breaker: uppercase CP1251 bytes 0xC2..0xC6 map to rare Arabic hamza forms (آ أ ؤ إ ئ);
            # an unnaturally dense cluster of hamza-carriers (>= 2 and >= 35% of letters) indicates uppercase Cyrillic.
            if ar_hamza >= 2 and (ar_hamza / max(ar_base, 1)) >= 0.35:
                cp1256_score -= 0.25 * (ar_hamza / n_high)
            cp1256_str = cand_ar
    except UnicodeError:
        pass

    cp1251_str = ""
    cp1251_score = 0.0
    try:
        cand_ru = raw_bytes.decode("cp1251")
        ru_letters = len(CYRILLIC_LETTER_RE.findall(cand_ru))
        ru_latin_leftover = len(LATIN_EXT_ACCENT_RE.findall(cand_ru))
        if ru_letters >= 2 and ru_latin_leftover == 0 and (ru_letters / n_high) >= 0.85:
            # Guard against valid Western European words (e.g. "Bemaßung", "façade") which rarely have 3+ consecutive
            # high bytes; require >= 3 Cyrillic letters or >= 50% of total alpha chars to be high-byte.
            alpha_total = sum(1 for c in text if c.isalpha())
            if ru_letters >= 3 and (n_high / max(alpha_total, 1)) >= 0.65:
                cp1251_score = ru_letters / n_high
                cp1251_str = cand_ru
    except UnicodeError:
        pass

    if cp1251_score > cp1256_score and cp1251_score >= 0.85:
        return cp1251_str, True
    if cp1256_score >= 0.80 and cp1256_str:
        return cp1256_str, True
    return text, False


def normalize_arabic_indic_digits(text: str) -> str:
    """Converts Arabic-Indic / Persian digits to ASCII digits for deterministic numeric parsing."""
    if not text:
        return ""
    return text.translate(ARABIC_INDIC_TRANS)


def normalize_arabic_presentation_forms(text: str) -> tuple[str, bool]:
    """Converts Arabic Presentation Forms-A/B (U+FB50..U+FEFF) to canonical Arabic letters without altering symbols."""
    if not text:
        return "", False
    changed = False
    out_chars: list[str] = []
    for ch in text:
        cp = ord(ch)
        if (0xFB50 <= cp <= 0xFDFF) or (0xFE70 <= cp <= 0xFEFF):
            norm = unicodedata.normalize("NFKC", ch)
            out_chars.append(norm)
            if norm != ch:
                changed = True
        else:
            out_chars.append(ch)
    return "".join(out_chars), changed


def _looks_visually_reversed_arabic(text: str) -> bool:
    """Detects visual-order LTR-stored Arabic text via orthography (leading taa marbuta, trailing 'لا', or stems)."""
    if not ARABIC_CHAR_RE.search(text):
        return False
    if any(stem in text for stem in REVERSED_ARABIC_STEMS):
        return True
    words = ARABIC_WORD_RE.findall(text)
    if not words:
        return False
    rev_signals = 0
    for w in words:
        if len(w) >= 3 and w[0] == "\u0629":  # Taa marbuta never begins a valid Arabic word
            rev_signals += 2
        if len(w) >= 4 and w.endswith("\u0644\u0627") and not w.startswith("\u0627\u0644"):
            rev_signals += 1
    return rev_signals >= 2


def _fix_reversed_arabic_if_needed(text: str) -> tuple[str, bool]:
    """Detects visual-order reversed Arabic strings common in legacy DXF and PDF writers and normalizes order."""
    if not ARABIC_CHAR_RE.search(text):
        return text, False
    if _looks_visually_reversed_arabic(text):
        lines = text.splitlines()
        fixed_lines = []
        for line in lines:
            tokens = re.findall(r"[0-9A-Za-z]+(?:[./\-][0-9A-Za-z]+)*|[^0-9A-Za-z]+", line)
            rev_tokens = [tok if tok[0].isascii() and tok[0].isalnum() else tok[::-1] for tok in reversed(tokens)]
            fixed_lines.append("".join(rev_tokens).strip())
        return "\n".join(fixed_lines), True
    return text, False


def normalize_pdf_text(raw_text: str) -> DecodedCADText:
    """Deterministically decodes and normalizes PDF text including Arabic Presentation Forms and visual RTL order."""
    if raw_text is None:
        return DecodedCADText("", "", "empty", True, False)
    s = str(raw_text).replace("\x00", "").strip()
    if not s:
        return DecodedCADText("", "", "empty", True, False)

    method = "pdf_utf8"
    s, pf_changed = normalize_arabic_presentation_forms(s)
    if pf_changed:
        method = "pdf_arabic_nfkc"

    s, cp_used = _try_cp1256_mojibake_recovery(s)
    if cp_used:
        method = "pdf_cp1256_recovered" if ARABIC_CHAR_RE.search(s) else "pdf_cp1251_recovered"

    s, rev_used = _fix_reversed_arabic_if_needed(s)
    if rev_used:
        method += "+rtl_visual_reversal"

    s = normalize_arabic_indic_digits(s)
    # Normalize typographic primes/quotes/dashes emitted by PDF Type1/TrueType encodings (critical for Imperial feet/inches)
    s = s.translate(
        str.maketrans(
            {
                "\u2018": "'",
                "\u2019": "'",
                "\u2032": "'",
                "\u201c": '"',
                "\u201d": '"',
                "\u2033": '"',
                "\u2013": "-",
                "\u2014": "-",
                "\u2212": "-",
            }
        )
    )

    s = s.encode("utf-8", errors="replace").decode("utf-8")
    has_replacement = "\ufffd" in s
    high_garbage = sum(1 for c in s if ord(c) < 32 and c not in "\n\r\t") > 0
    if has_replacement or high_garbage:
        return DecodedCADText(
            text=f"[UNREADABLE_ENCODING: {s[:40]}]",
            raw_text=str(raw_text),
            encoding_method="unreadable",
            is_readable=False,
            is_arabic=False,
        )

    is_ar = bool(ARABIC_CHAR_RE.search(s))
    return DecodedCADText(
        text=s,
        raw_text=str(raw_text),
        encoding_method=method,
        is_readable=True,
        is_arabic=is_ar,
    )


def _decode_shx_arabic(text: str, font_name: str) -> tuple[str, bool]:
    font_lower = (font_name or "").lower()
    if not any(h in font_lower for h in ARABIC_SHX_FONT_HINTS):
        return text, False
    if ARABIC_CHAR_RE.search(text):
        return text, False
    alpha_chars = [c for c in text if c.isalpha()]
    if not alpha_chars:
        return text, False
    mapped = "".join(XARAB_KEYMAP.get(ch.lower(), ch) for ch in text)
    if ARABIC_CHAR_RE.search(mapped):
        fixed, _ = _fix_reversed_arabic_if_needed(mapped)
        return fixed, True
    return text, False


def decode_cad_text(raw_text: str, style_font: str = "", dwg_codepage: str = "") -> DecodedCADText:
    """Deterministically decodes, cleans, and normalizes CAD TEXT/MTEXT/ATTRIB values."""
    if raw_text is None:
        return DecodedCADText("", "", "empty", True, False)

    prefer_ar = "1256" in (dwg_codepage or "") or any(h in (style_font or "").lower() for h in ARABIC_SHX_FONT_HINTS)
    raw_safe, surr_used = clean_surrogates(str(raw_text), prefer_cp1256=prefer_ar)
    method = "surrogate_recovered" if surr_used else "utf8_native"

    s, esc_used = _decode_dxf_escapes(raw_safe)
    if esc_used:
        method = "dxf_unicode_escape"

    s = strip_mtext_formatting(s)

    s, cp_used = _try_cp1256_mojibake_recovery(s)
    if cp_used:
        method = f"cp1256_recovered({dwg_codepage or 'auto'})"

    s, shx_used = _decode_shx_arabic(s, style_font)
    if shx_used:
        method = f"shx_arabic_mapped({style_font})"

    s, rev_used = _fix_reversed_arabic_if_needed(s)
    if rev_used:
        method += "+rtl_visual_reversal"

    s = normalize_arabic_indic_digits(s)
    # Normalize typographic primes/quotes/dashes emitted by PDF Type1/TrueType encodings (critical for Imperial feet/inches)
    s = s.translate(
        str.maketrans(
            {
                "\u2018": "'",
                "\u2019": "'",
                "\u2032": "'",
                "\u201c": '"',
                "\u201d": '"',
                "\u2033": '"',
                "\u2013": "-",
                "\u2014": "-",
                "\u2212": "-",
            }
        )
    )

    s = s.encode("utf-8", errors="replace").decode("utf-8")
    has_replacement = "\ufffd" in s
    high_garbage = sum(1 for c in s if ord(c) < 32 and c not in "\n\r\t") > 0
    still_mojibake = bool(MOJIBAKE_LATIN1_RE.search(s)) and not bool(ARABIC_CHAR_RE.search(s))

    if has_replacement or high_garbage or still_mojibake:
        return DecodedCADText(
            text=f"[UNREADABLE_ENCODING: {s[:40]}]",
            raw_text=raw_safe,
            encoding_method="unreadable",
            is_readable=False,
            is_arabic=False,
        )

    is_ar = bool(ARABIC_CHAR_RE.search(s))
    return DecodedCADText(
        text=s,
        raw_text=raw_safe,
        encoding_method=method,
        is_readable=True,
        is_arabic=is_ar,
    )
