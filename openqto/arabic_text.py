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
AUTOCAD_PCT_RE = re.compile(r"%%([%uUoOkKcCpPdD])")
_AUTOCAD_PCT_MAP: dict[str, str] = {
    "%": "%",
    "u": "",
    "U": "",
    "o": "",
    "O": "",
    "k": "",
    "K": "",
    "c": "Ø",
    "C": "Ø",
    "p": "±",
    "P": "±",
    "d": "°",
    "D": "°",
}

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
LATIN_ALPHA_WORD_RE = re.compile(r"[A-Za-z\u00C0-\u00FF]+")
SURROGATE_RE = re.compile(r"[\uDC80-\uDCFF]+")
ARABIC_SHX_FONT_HINTS = ("xarab", "sosa", "arab", "kufi", "naskh", "alfont", "medad")

REVERSED_ARABIC_STEMS = (
    "ةفرغ", "مامح", "خبطم", "لابقتسا", "مون", "ملس",
    "كابش", "دومع", "ةرمك", "ةطلب", "ةطالب", "طئاح", "روحم",
    "بوسنم", "عاطق", "ةهجاو", "لوجد", "يسيئر", "رودلا", "يضرأ",
    "يضرا", "رركتم", "تاساسا", "تاساسأ", "دعاوق", "تالمس", "ةدايع",
    "لمعم", "ةلاص", "بتكم", "نزخم", "لخدم", "تامدخ", "طقسم",
    "يقفا", "يقفأ", "سايقم", "ةدعاق", "ليصافت", "ةلصفت",
    "ىضرملا", "عئاضب", "ةرادإ", "ةرادا", "ليلاحت", "ميقعت",
)
REVERSED_ARABIC_STEMS_SET: frozenset[str] = frozenset(REVERSED_ARABIC_STEMS)

ARABIC_HEAD_NOUNS: frozenset[str] = frozenset({
    "غرفة", "غرف", "حمام", "مطبخ", "صالة", "دور", "طابق", "بلاطة",
    "كمرة", "عمود", "قاعدة", "باب", "شباك", "حائط", "سلم", "منسوب",
    "مسقط", "قطاع", "واجهة", "جدول", "تفصيلة", "مخطط", "لوحة", "مدخل",
    "ممر", "مكتب", "مخزن", "مستودع", "عيادة", "معمل", "قاعة", "منور",
    "تراس", "شرفة", "بلكونة", "محور", "مقياس", "أساسات", "اساسات",
})
ARABIC_MODIFIER_WORDS: frozenset[str] = frozenset({
    "نوم", "معيشة", "سفرة", "استقبال", "طعام", "ضيوف", "أطفال", "اطفال",
    "ماستر", "رئيسي", "أرضي", "ارضي", "متكرر", "أول", "اول", "ثاني",
    "أفقي", "افقي", "نمطي", "خلفي", "أمامي", "امامي", "جانبي", "داخلي",
    "خارجي", "عمومي", "خاص", "خدمات", "ملابس", "غسيل", "اجتماعات",
    "انتظار", "فحص", "كشف", "تعقيم", "حراسة",
})

ARABIC_INDIC_TRANS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٬", "01234567890123456789.,")
BIDI_BRACKET_MIRROR_TRANS = str.maketrans("()[]{}<>", ")(][}{><")
ARABIC_WORD_RE = re.compile(r"[\u0600-\u06FF]+")
ARABIC_ANY_WORD_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]+")
RTL_LTR_TOKEN_RE = re.compile(
    r"[0-9A-Za-z\u0660-\u0669\u06F0-\u06F9]+(?:[./\-\u066B\u066C][0-9A-Za-z\u0660-\u0669\u06F0-\u06F9]+)*"
    r"|[^0-9A-Za-z\u0660-\u0669\u06F0-\u06F9]+"
)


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
    """Strips AutoCAD MTEXT and legacy %% formatting control codes cleanly while preserving content."""
    if not raw:
        return ""
    s = raw.replace("\\P", "\n").replace("\\~", " ")
    s = MTEXT_FMT_RE.sub(lambda m: m.group(1) if m.group(1) else "", s)
    s = AUTOCAD_PCT_RE.sub(lambda m: _AUTOCAD_PCT_MAP[m.group(1)], s)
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


def _has_dense_high_byte_word(text: str, *, min_high: int = 3, min_ratio: float = 0.60) -> bool:
    """Distinguishes true single-byte mojibake words from valid Western European UTF-8 accented words.

    Valid European words (e.g. 'Maßänderung', 'créée', 'Größe', 'construção', 'étanchéité') have predominantly
    ASCII Latin letters with 1-2 accented characters, whereas CP1256/CP1251 mojibake has dense high-byte runs.
    """
    for tok in LATIN_ALPHA_WORD_RE.findall(text):
        n_hi = sum(1 for ch in tok if 0xC0 <= ord(ch) <= 0xFF)
        if n_hi >= min_high and (n_hi / len(tok)) >= min_ratio and MOJIBAKE_LATIN1_RE.search(tok):
            return True
    return False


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
    # Guard against valid Western European UTF-8 words (e.g. 'Maßänderung', 'créée', 'Größe', 'construção')
    if not _has_dense_high_byte_word(text, min_high=3, min_ratio=0.60):
        return text, False
    try:
        raw_bytes = text.encode("latin-1")
    except UnicodeError:
        return text, False

    high_bytes = [b for b in raw_bytes if b >= 0x80]
    if len(high_bytes) < 3:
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
        cp1256_ar_bytes = sum(1 for b in high_bytes if 0xC1 <= b <= 0xED)
        if (
            ar_base >= 3
            and (cp1256_ar_bytes / n_high) >= 0.75
            and (ar_tashkeel + ar_latin_leftover) <= max(1, int(n_high * 0.10))
        ):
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
        if ru_letters >= 3 and ru_latin_leftover == 0 and (ru_letters / n_high) >= 0.85:
            alpha_total = sum(1 for c in text if c.isalpha() or 0xC0 <= ord(c) <= 0xFF)
            if (n_high / max(alpha_total, 1)) >= 0.60:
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
    """Detects visual-order LTR-stored Arabic via whole-word stems and orthography, avoiding false reversals."""
    if not ARABIC_CHAR_RE.search(text):
        return False
    norm_text, _ = normalize_arabic_presentation_forms(text)
    words = ARABIC_WORD_RE.findall(norm_text)
    if not words:
        return False

    stem_hits = 0
    leading_taa_hits = 0
    leading_impossible_hits = 0
    trailing_al_hits = 0
    logical_signals = 0

    for w in words:
        if w in REVERSED_ARABIC_STEMS_SET:
            stem_hits += 1
        if len(w) >= 3 and w[0] == "\u0629":  # Taa marbuta never begins a valid Arabic word
            leading_taa_hits += 1
        if len(w) >= 3 and w[0] in ("\u0649", "\u0624", "\u0626"):
            leading_impossible_hits += 1
        if len(w) >= 4 and w.endswith("\u0644\u0627") and not w.startswith("\u0627\u0644"):
            trailing_al_hits += 1

        if len(w) >= 3 and w[-1] == "\u0629":  # Taa marbuta at word end is strong logical Arabic
            logical_signals += 2
        if len(w) >= 4 and w.startswith("\u0627\u0644") and not w.endswith("\u0644\u0627"):
            logical_signals += 2
        if len(w) >= 3 and w[0] in ("\u0623", "\u0625", "\u0622"):
            logical_signals += 1
        if len(w) >= 3 and w[-1] == "\u0649":
            logical_signals += 1

    rev_strong = stem_hits * 3 + leading_taa_hits * 3 + leading_impossible_hits * 2
    if rev_strong > 0 and rev_strong > logical_signals:
        return True
    return logical_signals == 0 and trailing_al_hits >= 2


def _score_arabic_phrase_order(phrase: str) -> int:
    """Scores logical Arabic noun-modifier word ordering (head noun before modifier / definite genitive)."""
    words = ARABIC_WORD_RE.findall(phrase)
    if len(words) < 2:
        return 0
    score = 0
    first, last = words[0], words[-1]
    if first in ARABIC_HEAD_NOUNS:
        score += 2
    if last in ARABIC_HEAD_NOUNS and first not in ARABIC_HEAD_NOUNS:
        score -= 2
    if last in ARABIC_MODIFIER_WORDS:
        score += 1
    if first in ARABIC_MODIFIER_WORDS and last not in ARABIC_MODIFIER_WORDS:
        score -= 1
    if not first.startswith("\u0627\u0644") and last.startswith("\u0627\u0644") and len(last) >= 4:
        score += 1
    if first.startswith("\u0627\u0644") and len(first) >= 4 and last in ARABIC_HEAD_NOUNS and not last.startswith("\u0627\u0644"):
        score -= 1
    return score


def _reverse_visual_rtl_line(line: str) -> str:
    """Reverses a visual LTR-stored Arabic line while keeping Latin/numeric runs LTR and mirroring brackets."""
    tokens = RTL_LTR_TOKEN_RE.findall(line)
    rev_tokens: list[str] = []
    for tok in reversed(tokens):
        if tok and ((tok[0].isascii() and tok[0].isalnum()) or ("\u0660" <= tok[0] <= "\u0669") or ("\u06F0" <= tok[0] <= "\u06F9")):
            rev_tokens.append(tok)
        else:
            rev_tokens.append(tok[::-1].translate(BIDI_BRACKET_MIRROR_TRANS))
    return "".join(rev_tokens).strip()


def _reverse_arabic_words_in_place(line: str) -> str:
    """Reverses characters within each Arabic word while preserving word order (word-wise reversed exports)."""
    return ARABIC_ANY_WORD_RE.sub(lambda m: m.group(0)[::-1], line).strip()


def _reverse_arabic_text_smart(text: str) -> str:
    """Normalizes reversed Arabic lines, distinguishing full-line visual RTL from word-wise reversed exports."""
    fixed_lines: list[str] = []
    for line in text.splitlines():
        cand_full = _reverse_visual_rtl_line(line)
        norm_full, _ = normalize_arabic_presentation_forms(cand_full)
        ar_words_line = ARABIC_WORD_RE.findall(norm_full)
        if len(ar_words_line) >= 2:
            cand_wordwise = _reverse_arabic_words_in_place(line)
            norm_wordwise, _ = normalize_arabic_presentation_forms(cand_wordwise)
            if _score_arabic_phrase_order(norm_wordwise) > _score_arabic_phrase_order(norm_full):
                fixed_lines.append(cand_wordwise)
                continue
        fixed_lines.append(cand_full)
    return "\n".join(fixed_lines)


def _fix_reversed_arabic_if_needed(text: str) -> tuple[str, bool]:
    """Detects visual-order reversed Arabic strings common in legacy DXF and PDF writers and normalizes order."""
    if not ARABIC_CHAR_RE.search(text):
        return text, False
    if _looks_visually_reversed_arabic(text):
        return _reverse_arabic_text_smart(text), True
    return text, False


def _normalize_arabic_pf_and_rtl(text: str) -> tuple[str, bool, bool]:
    """Normalizes digits, Presentation Forms-A/B, and visual RTL order while preserving Lam-Alef ligatures."""
    s_dig = normalize_arabic_indic_digits(text)
    s_nfkc, pf_changed = normalize_arabic_presentation_forms(s_dig)
    if not _looks_visually_reversed_arabic(s_nfkc):
        return s_nfkc, pf_changed, False
    if pf_changed:
        # Reverse BEFORE NFKC expansion so single-codepoint Presentation Form ligatures (e.g. U+FEFC Lam-Alef)
        # reverse position atomically while keeping their logical 'لا' character order after NFKC.
        s_rev = _reverse_arabic_text_smart(s_dig)
        s_final, _ = normalize_arabic_presentation_forms(s_rev)
        return s_final, True, True
    return _reverse_arabic_text_smart(s_nfkc), False, True


def normalize_pdf_text(raw_text: str) -> DecodedCADText:
    """Deterministically decodes and normalizes PDF text including Arabic Presentation Forms and visual RTL order."""
    if raw_text is None:
        return DecodedCADText("", "", "empty", True, False)
    s = str(raw_text).replace("\x00", "").strip()
    if not s:
        return DecodedCADText("", "", "empty", True, False)

    method = "pdf_utf8"
    s, cp_used = _try_cp1256_mojibake_recovery(s)
    if cp_used:
        method = "pdf_cp1256_recovered" if ARABIC_CHAR_RE.search(s) else "pdf_cp1251_recovered"

    s, pf_changed, rev_used = _normalize_arabic_pf_and_rtl(s)
    if pf_changed and not cp_used:
        method = "pdf_arabic_nfkc"
    if rev_used:
        method += "+rtl_visual_reversal"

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

    s, pf_changed, rev_used = _normalize_arabic_pf_and_rtl(s)
    if pf_changed and method == "utf8_native":
        method = "cad_arabic_nfkc"
    if rev_used:
        method += "+rtl_visual_reversal"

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
    still_mojibake = (
        not bool(ARABIC_CHAR_RE.search(s))
        and not bool(CYRILLIC_LETTER_RE.search(s))
        and _has_dense_high_byte_word(s, min_high=3, min_ratio=0.60)
    )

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
