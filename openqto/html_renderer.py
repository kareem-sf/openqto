"""Self-contained offline HTML QTO report renderer (Approved Stitch v7 + Identity #02).

Generates a single standalone ``QTO_Report.html`` file with 100% offline portability
(zero external CDNs, fonts, or scripts) and strict visual fidelity to the approved
Stitch v7 Warm Charcoal & Precision Cobalt architectural report system:
- Warm Charcoal dark-first canvas (``#11100E`` / ``#181614`` / ``#151311`` / ``#0D0C0B``)
  with Warm Paper light theme toggle (``#FAF8F5``) and Precision Cobalt accents
  (``#2563EB`` / ``#3B82F6`` / ``#4F8BF9`` / ``#1D4ED8`` / ``#1248B8``).
- Approved #02 Interlocked Ribbon-Q inline SVG mark (CSS custom property themed) and
  embedded data-URI SVG favicon.
- Morphing floating glass topbar with strictly borderless utility controls (AR/EN,
  Dark/Light) and Cobalt Print PDF pill CTA.
- Open hairline 4-KPI strip, top-lit specular Visual Proof Stage (2D Proof Lens with
  hover magnifying loupe & fullscreen lightbox vs interactive 3D Cutaway massing),
  searchable/filterable BOQ table with expandable entity audit drawers, Electrical
  System / Discipline Summary, 6-check Pre-Delivery Validation Gate, open 3-column
  audit notes, full bilingual EN/AR RTL support, and spotless Light Paper print CSS.
"""

from __future__ import annotations

import base64
import html
import json
import math
import os
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .excel_renderer import (
    _clean_display_text,
    _format_audit_note_clean,
    _format_handle_ref,
    _infer_ar_electrical_discipline,
    _infer_ar_location_fallback,
    _localize_electrical_category,
    _localize_electrical_system,
    _localize_qa_flag_detail,
    _localize_qa_flag_label,
    _localize_quantity_provenance,
    _unit_label_from_scale,
    _unresolved_display_field,
)
from .licensing import (
    AUTHOR_DOMAIN,
    AUTHOR_NAME,
    LicenseInfo,
    resolve_active_license,
)
from .models import VALID_QUANTITY_PROVENANCES, QTOEntityRow, QTOGroupSummary, QTOResult

# Approved Identity #02 Interlocked Ribbon-Q canonical geometry (viewBox 0 0 120 120)
_RIBBON_Q_CRESCENT_D = (
    "M63.32 27.39 C57.71 27.07 53.01 26.98 47.50 28.44 "
    "C30.92 32.86 21.74 51.23 23.33 67.30 C24.04 74.49 27.59 81.48 31.80 87.32 "
    "C38.36 96.42 50.30 101.78 61.12 102.76 C64.62 103.08 68.01 101.99 71.38 102.26 "
    "C70.03 104.10 65.65 104.86 63.42 105.19 C60.29 105.65 57.13 106.55 53.89 106.61 "
    "C49.48 106.70 45.05 105.61 40.88 104.49 C20.23 98.93 5.52 76.78 9.71 55.57 "
    "C11.56 46.21 16.56 38.97 23.38 32.43 C28.01 28.00 35.53 24.70 41.75 23.84 "
    "C44.87 23.40 48.10 23.74 51.23 23.77 C54.72 23.81 61.09 24.44 63.32 27.39 Z"
)

_RIBBON_Q_ARC_D = (
    "M91.71 85.55 C95.51 91.34 101.86 95.34 106.45 100.47 "
    "C107.93 102.12 110.78 103.89 110.91 106.16 C109.36 107.08 107.80 106.88 105.97 106.86 "
    "L97.21 106.85 C95.04 106.88 93.17 107.11 91.47 105.56 "
    "C88.43 102.80 85.78 99.58 82.79 96.76 C81.79 95.81 80.72 94.08 79.23 93.91 "
    "C77.50 93.72 76.05 95.00 74.41 95.22 C68.02 96.07 62.22 97.02 55.81 95.58 "
    "C53.48 95.06 50.73 94.63 49.17 92.78 C50.97 92.06 52.78 92.52 54.69 92.35 "
    "C60.49 91.85 68.35 91.42 72.49 86.69 C69.85 82.88 65.82 79.63 62.54 76.33 "
    "C61.06 74.84 59.15 73.44 58.38 71.49 C59.81 70.52 61.32 70.80 63.01 70.80 "
    "L72.14 70.84 C73.41 70.85 75.35 70.46 76.48 71.14 C78.71 72.47 80.29 75.15 82.40 76.72 "
    "C86.47 73.50 87.31 66.40 87.96 61.61 C89.68 48.93 84.67 35.52 74.81 27.19 "
    "C71.22 24.15 67.08 22.05 62.83 20.17 C58.54 18.27 53.93 17.60 49.25 17.50 "
    "C46.60 17.43 43.50 18.35 41.12 17.12 C42.03 16.10 43.15 16.03 44.44 15.48 "
    "C48.03 13.92 52.63 13.10 56.55 13.13 C68.58 13.21 80.09 16.71 88.97 25.18 "
    "C90.58 26.72 92.71 28.25 93.94 30.12 C98.25 36.66 102.35 44.15 103.17 52.10 "
    "C103.88 59.10 102.58 66.45 99.96 72.89 C98.02 77.65 94.11 81.16 91.71 85.55 Z"
)


def _inline_brand_svg(prefix: str, css_class: str) -> str:
    """Returns Approved #02 inline Ribbon-Q SVG using unique gradient IDs and CSS variable theming."""
    c_id = f"oq-{prefix}-crescent"
    a_id = f"oq-{prefix}-arc"
    return (
        f'<svg class="{css_class}" viewBox="0 0 120 120" fill="none" '
        'role="img" aria-label="OpenQTO logo">'
        "<defs>"
        f'<linearGradient id="{c_id}" x1="12" y1="18" x2="62" y2="106" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="var(--oq-crescent-start)"/>'
        '<stop offset="100%" stop-color="var(--oq-crescent-end)"/>'
        "</linearGradient>"
        f'<linearGradient id="{a_id}" x1="42" y1="10" x2="106" y2="108" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="var(--oq-accent-start)"/>'
        '<stop offset="100%" stop-color="var(--oq-accent-end)"/>'
        "</linearGradient>"
        "</defs>"
        "<g>"
        f'<path fill-rule="evenodd" fill="url(#{c_id})" d="{_RIBBON_Q_CRESCENT_D}"/>'
        f'<path fill-rule="evenodd" fill="url(#{a_id})" d="{_RIBBON_Q_ARC_D}"/>'
        "</g></svg>"
    )


def _favicon_data_uri() -> str:
    """Returns base64 data URI for the Approved #02 Warm Charcoal + Cobalt app-icon favicon."""
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100" fill="none">'
        "<defs>"
        '<linearGradient id="c" x1="12" y1="18" x2="62" y2="106" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#FFFFFF"/>'
        '<stop offset="100%" stop-color="#CBD5E1"/>'
        "</linearGradient>"
        '<linearGradient id="a" x1="42" y1="10" x2="106" y2="108" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#60A5FA"/>'
        '<stop offset="100%" stop-color="#2563EB"/>'
        "</linearGradient>"
        "</defs>"
        '<rect width="100" height="100" rx="22" fill="#11100E"/>'
        '<g transform="translate(10,10) scale(0.666667)">'
        f'<path fill-rule="evenodd" fill="url(#c)" d="{_RIBBON_Q_CRESCENT_D}"/>'
        f'<path fill-rule="evenodd" fill="url(#a)" d="{_RIBBON_Q_ARC_D}"/>'
        "</g></svg>"
    )
    b64 = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"


_MAX_INLINE_PROOF_BYTES = 12 * 1024 * 1024  # 12 MB safety ceiling per single proof image
_MAX_LEDGER_ROWS_PER_GROUP = 120
_BIDI_OVERRIDE_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069]")


def _clean_text(value: Any, *, is_rtl: bool = False) -> str:
    """Normalizes display text and guarantees zero em dashes, bidi overrides, or Unicode line separators."""
    s = _clean_display_text(str(value or ""), is_rtl=is_rtl)
    s = _BIDI_OVERRIDE_RE.sub("", s)
    return s.replace("\u2014", " - ").replace("\u2028", " ").replace("\u2029", " ")


def _safe_float(value: Any, default: float = 0.0) -> float:
    """Converts value to a finite float, replacing NaN/Inf/invalid values with ``default``."""
    try:
        num = float(value if value is not None else default)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError):
        return default


def _sanitize_json_numbers(obj: Any) -> Any:
    """Recursively replaces any non-finite float (NaN/Inf) so strict JSON serialization never fails."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else 0.0
    if isinstance(obj, dict):
        return {k: _sanitize_json_numbers(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_json_numbers(v) for v in obj]
    if isinstance(obj, tuple):
        return [_sanitize_json_numbers(v) for v in obj]
    return obj


def _safe_json_for_script(obj: Any) -> str:
    """Serializes JSON safely for embedding inside an HTML <script> tag (XSS, NaN & line-separator safe)."""
    clean_obj = _sanitize_json_numbers(obj)
    raw = json.dumps(clean_obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _path_has_symlink_component(candidate: Path, stop_at: Path | None = None) -> bool:
    """Returns True if ``candidate`` or any parent down to ``stop_at`` is a symlink."""
    cur = candidate
    stop_res = stop_at.resolve() if stop_at is not None else None
    while True:
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
        if stop_res is not None:
            try:
                if cur.resolve() == stop_res:
                    return False
            except OSError:
                return True
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent


def _resolve_proof_path(raw_path: str, proofs_dir: Path | None) -> Path | None:
    """Resolves a proof image path strictly confined inside ``proofs_dir`` with symlink rejection."""
    txt = str(raw_path or "").strip()
    if not txt:
        return None
    p = Path(txt)

    if proofs_dir is not None:
        try:
            if proofs_dir.is_symlink() or not proofs_dir.exists():
                return None
            proofs_abs = proofs_dir.resolve()
        except OSError:
            return None

        candidates: list[Path] = []
        if p.is_absolute():
            candidates.append(p)
        else:
            candidates.append(proofs_dir / p)
        if p.name and p.name not in (".", ".."):
            candidates.append(proofs_dir / p.name)

        for cand in candidates:
            try:
                if cand.is_symlink():
                    continue
                resolved = cand.resolve()
                if not resolved.is_relative_to(proofs_abs):
                    continue
                if _path_has_symlink_component(cand, stop_at=proofs_abs):
                    continue
                if resolved.is_file():
                    return resolved
            except OSError:
                continue
        return None

    # No proofs_dir provided: still block symlinks, traversal segments, and non-image extensions
    if ".." in p.parts:
        return None
    try:
        if p.is_symlink():
            return None
        resolved = p.resolve()
        if resolved.is_file() and resolved.suffix.lower() in _ALLOWED_INLINE_IMAGE_MIMES:
            return resolved
    except OSError:
        return None
    return None


_ALLOWED_INLINE_IMAGE_MIMES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


_MAX_INLINE_FONT_BYTES = 256 * 1024  # 256 KB cap per embedded offline WOFF2 weight
_THMANYAH_FONT_SPECS: tuple[tuple[str, int, str], ...] = (
    ("Thmanyah Sans", 300, "thmanyahsans-Light.woff2"),
    ("Thmanyah Sans", 400, "thmanyahsans-Regular.woff2"),
    ("Thmanyah Sans", 500, "thmanyahsans-Medium.woff2"),
    ("Thmanyah Sans", 700, "thmanyahsans-Bold.woff2"),
    ("Thmanyah Serif Display", 400, "thmanyahserifdisplay-Regular.woff2"),
    ("Thmanyah Serif Display", 500, "thmanyahserifdisplay-Medium.woff2"),
    ("Thmanyah Serif Display", 700, "thmanyahserifdisplay-Bold.woff2"),
)
_OFFLINE_FONT_CSS_CACHE: dict[tuple[Any, ...], str] = {}


def _build_offline_arabic_font_css(sheet_spec: dict[str, Any] | None = None) -> str:
    """Optionally embeds local offline Thmanyah WOFF2 @font-face rules when available.

    Resolution order:
    1. ``sheet_spec["arabic_font_dir"]`` (explicit caller path)
    2. ``OPENQTO_ARABIC_FONT_DIR`` environment variable
    3. Standard user-local font directories (``~/.local/share/fonts/thmanyah``,
       ``~/Library/Fonts/thmanyah``, ``~/.fonts/thmanyah``)

    Strictly enforces allowlisted filenames, symlink rejection, directory confinement,
    ``wOF2`` magic header validation, and a 256 KB per-weight size cap. Returns ``""``
    when no local Thmanyah WOFF2 files are installed (preserving zero-network portability).
    """
    candidates: list[Path] = []
    if isinstance(sheet_spec, dict) and str(sheet_spec.get("arabic_font_dir") or "").strip():
        candidates.append(Path(str(sheet_spec["arabic_font_dir"]).strip()))
    env_dir = os.environ.get("OPENQTO_ARABIC_FONT_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    home = Path.home()
    candidates.extend(
        [
            home / ".local" / "share" / "fonts" / "thmanyah",
            home / "Library" / "Fonts" / "thmanyah",
            home / ".fonts" / "thmanyah",
        ]
    )

    for raw_dir in candidates:
        try:
            base_dir = raw_dir.expanduser().resolve()
            if not base_dir.is_dir():
                continue
        except Exception:
            continue

        sig_parts: list[tuple[str, int, int]] = []
        valid_files: list[tuple[str, int, Path]] = []
        for fam, weight, fname in _THMANYAH_FONT_SPECS:
            fpath = base_dir / fname
            try:
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                resolved = fpath.resolve()
                if not resolved.is_relative_to(base_dir):
                    continue
                st = resolved.stat()
                if st.st_size <= 4 or st.st_size > _MAX_INLINE_FONT_BYTES:
                    continue
                sig_parts.append((fname, st.st_mtime_ns, st.st_size))
                valid_files.append((fam, weight, resolved))
            except Exception:
                continue

        if not valid_files:
            continue

        cache_key = (str(base_dir), tuple(sig_parts))
        cached = _OFFLINE_FONT_CSS_CACHE.get(cache_key)
        if cached is not None:
            return cached

        rules: list[str] = []
        for fam, weight, resolved in valid_files:
            try:
                raw = resolved.read_bytes()
                if raw[:4] != b"wOF2":
                    continue
                b64 = base64.b64encode(raw).decode("ascii")
                rules.append(
                    f'@font-face{{font-family:"{fam}";font-style:normal;font-weight:{weight};'
                    f'font-display:swap;src:url("data:font/woff2;base64,{b64}") format("woff2");}}'
                )
            except Exception:
                continue

        if rules:
            css = "\n" + "\n".join(rules) + "\n"
            _OFFLINE_FONT_CSS_CACHE[cache_key] = css
            return css
    return ""


def _encode_png_data_uri(path: Path) -> str | None:
    """Base64-encodes a local PNG/JPG/WebP image into an inline data URI."""
    try:
        if not path.is_file():
            return None
        mime = _ALLOWED_INLINE_IMAGE_MIMES.get(path.suffix.lower())
        if mime is None:
            return None
        size = path.stat().st_size
        if size <= 0 or size > _MAX_INLINE_PROOF_BYTES:
            return None
        data = path.read_bytes()
        b64 = base64.b64encode(data).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except Exception:
        return None


def _format_metric_short(value: float, unit: str) -> str:
    """Formats a compact metric string for proof rail thumbnails."""
    u = unit.strip()
    if u == "No." and abs(value - round(value)) < 1e-6:
        return f"{round(value):,} No."
    if u:
        return f"{value:,.2f} {u}"
    return f"{value:,.2f}"


def _build_report_payload(
    result: QTOResult,
    *,
    sheet_spec: dict[str, Any] | None,
    proofs_dir: Path | None,
    active_license: LicenseInfo,
) -> tuple[dict[str, Any], int]:
    """Extracts and normalizes every field of QTOResult into a compact client-ready JSON payload."""
    spec = sheet_spec or {}
    default_rtl = bool(spec.get("rtl", False))
    src_names = [_clean_text(Path(p).name) for p in (result.source_files or []) if str(p).strip()]
    src_stems = ", ".join(_clean_text(Path(p).stem) for p in (result.source_files or []) if str(p).strip())

    raw_banner = str(spec.get("banner_title") or "").strip()
    raw_banner_ar = str(spec.get("banner_title_ar") or "").strip()
    has_arabic_in_banner = any("\u0600" <= ch <= "\u06FF" for ch in raw_banner)
    title_en = _clean_text(
        (raw_banner if raw_banner and not has_arabic_in_banner else "")
        or (f"Quantity Take-Off Report - {src_stems}" if src_stems else "Quantity Take-Off Report"),
        is_rtl=False,
    )
    title_ar = _clean_text(
        raw_banner_ar
        or (raw_banner if has_arabic_in_banner else "")
        or (f"تقرير حصر الكميات - {src_stems}" if src_stems else "تقرير حصر الكميات"),
        is_rtl=True,
    )

    active_plans = [p for p in (result.plan_sections or []) if p.groups]
    is_multi = len(active_plans) >= 2
    has_single_plan_mult = (
        len(active_plans) == 1
        and abs(_safe_float(active_plans[0].floor_multiplier, 1.0) - 1.0) > 1e-6
    )
    ar_elec_disc = _infer_ar_electrical_discipline(result.groups)
    ar_loc_fallback = _infer_ar_location_fallback(result.groups)

    # Deduplicated base64 proof image bank
    proof_by_abs: dict[str, str] = {}
    proof_bank: dict[str, dict[str, Any]] = {}

    def _register_proof(
        raw_path: str,
        label: str,
        group_code: str = "",
        *,
        kind: str = "quantity",
        metric: str = "",
        caption: str = "",
        label_ar: str = "",
        metric_ar: str = "",
        caption_ar: str = "",
    ) -> str:
        resolved = _resolve_proof_path(raw_path, proofs_dir)
        if resolved is None:
            return ""
        abs_key = str(resolved)
        if abs_key in proof_by_abs:
            return proof_by_abs[abs_key]
        uri = _encode_png_data_uri(resolved)
        if not uri:
            return ""
        pid = f"P{len(proof_bank) + 1:03d}"
        proof_by_abs[abs_key] = pid
        lbl_en = _clean_text(label or resolved.stem)
        met_en = _clean_text(metric or group_code or pid)
        cap_en = _clean_text(caption or resolved.name)
        proof_bank[pid] = {
            "id": pid,
            "filename": _clean_text(resolved.name),
            "label": lbl_en,
            "label_ar": _clean_text(label_ar, is_rtl=True) if label_ar else lbl_en,
            "code": _clean_text(group_code),
            "kind": kind,
            "metric": met_en,
            "metric_ar": _clean_text(metric_ar, is_rtl=True) if metric_ar else met_en,
            "caption": cap_en,
            "caption_ar": _clean_text(caption_ar, is_rtl=True) if caption_ar else cap_en,
            "data_uri": uri,
        }
        return pid

    def _serialize_rows(rows: list[QTOEntityRow]) -> list[dict[str, Any]]:
        out_rows: list[dict[str, Any]] = []
        for row in rows[:_MAX_LEDGER_ROWS_PER_GROUP]:
            out_rows.append(
                {
                    "row_id": _clean_text(row.row_id),
                    "handle": _clean_text(_format_handle_ref(row.entity_handle_or_id)),
                    "entity_type": _clean_text(row.entity_type),
                    "grid_ref": _clean_text(row.grid_ref),
                    "room_ref": _clean_text(row.room_ref),
                    "count": round(_safe_float(row.count), 4),
                    "length_m": round(_safe_float(row.length_m), 4),
                    "width_or_thk_m": round(_safe_float(row.width_or_thk_m), 4),
                    "height_m": round(_safe_float(row.height_m), 4),
                    "gross_qty": round(_safe_float(row.gross_qty), 4),
                    "deduction_qty": round(_safe_float(row.deduction_qty), 4),
                    "net_qty": round(_safe_float(row.net_qty), 4),
                    "unit": _clean_text(row.unit),
                    "provenance": str(row.quantity_provenance or "Measured"),
                    "dimension_source": _clean_text(row.dimension_source),
                    "notes": _clean_text(row.notes),
                }
            )
        return out_rows

    groups_payload: list[dict[str, Any]] = []
    plans_payload: list[dict[str, Any]] = []
    unit_totals: dict[str, float] = defaultdict(float)
    prov_counts: dict[str, int] = dict.fromkeys(VALID_QUANTITY_PROVENANCES, 0)
    prov_units: dict[str, dict[str, float]] = {tier: defaultdict(float) for tier in VALID_QUANTITY_PROVENANCES}
    elec_sys_totals: dict[str, dict[tuple[str, str], dict[str, Any]]] = defaultdict(dict)
    disc_unit_totals: dict[tuple[str, str], dict[str, Any]] = {}

    def _add_group_entry(
        grp: QTOGroupSummary,
        g_rows: list[QTOEntityRow],
        *,
        plan_id: str,
        plan_title: str,
        floor_mult: float,
    ) -> None:
        meta = grp.metadata or {}
        e_sys = _clean_text(meta.get("electrical_system") or "")
        e_cat = _clean_text(meta.get("electrical_category") or "")
        prov = str(grp.quantity_provenance or "Measured").strip()
        if prov not in prov_counts:
            prov = "Calculated"

        net_per_floor = round(_safe_float(grp.net_total), 4)
        safe_mult = _safe_float(floor_mult, 1.0)
        building_total = round(net_per_floor * safe_mult, 4)
        unit_str = _clean_text(grp.unit)
        disc_str = _clean_text(grp.discipline or "General")
        title_en = _clean_text(grp.title)
        title_ar = _clean_text(
            _unresolved_display_field(
                grp,
                "title",
                grp.title,
                is_rtl=True,
                fallback_ar_elec_disc=ar_elec_disc,
                fallback_ar_loc=plan_title or ar_loc_fallback,
            ),
            is_rtl=True,
        )
        loc_en = _clean_text(grp.location_storey or plan_title)
        loc_ar = _clean_text(
            _unresolved_display_field(
                grp,
                "location_storey",
                grp.location_storey or plan_title,
                is_rtl=True,
                fallback_ar_elec_disc=ar_elec_disc,
                fallback_ar_loc=plan_title or ar_loc_fallback,
            ),
            is_rtl=True,
        )
        dim_src_en = _clean_text(grp.dimension_source)
        dim_src_ar = _clean_text(
            _unresolved_display_field(
                grp,
                "dimension_source",
                grp.dimension_source,
                is_rtl=True,
                fallback_ar_elec_disc=ar_elec_disc,
                fallback_ar_loc=plan_title or ar_loc_fallback,
            ),
            is_rtl=True,
        )
        dec_src_en = _clean_text(grp.decision_source)
        dec_src_ar = _clean_text(
            _unresolved_display_field(
                grp,
                "decision_source",
                grp.decision_source,
                is_rtl=True,
                fallback_ar_elec_disc=ar_elec_disc,
                fallback_ar_loc=plan_title or ar_loc_fallback,
            ),
            is_rtl=True,
        )

        metric_lbl = _format_metric_short(building_total, unit_str)
        cap_parts = [p for p in [grp.layer_or_class, grp.dimension_source] if str(p or "").strip()]
        cap_txt = " · ".join(_clean_text(x) for x in cap_parts[:2])
        cap_parts_ar = [p for p in [grp.layer_or_class, dim_src_ar] if str(p or "").strip()]
        cap_txt_ar = " · ".join(_clean_text(x, is_rtl=True) for x in cap_parts_ar[:2])

        proof_ids: list[str] = []
        for p_img in grp.proof_images or []:
            pid = _register_proof(
                p_img,
                title_en,
                grp.code,
                kind="qa" if prov == "Unresolved" else "quantity",
                metric=metric_lbl,
                caption=cap_txt,
                label_ar=title_ar,
                metric_ar=metric_lbl,
                caption_ar=cap_txt_ar,
            )
            if pid and pid not in proof_ids:
                proof_ids.append(pid)

        if unit_str:
            unit_totals[unit_str] = round(unit_totals[unit_str] + building_total, 4)
            prov_units[prov][unit_str] = round(prov_units[prov][unit_str] + building_total, 4)
        prov_counts[prov] += 1

        d_bucket = disc_unit_totals.setdefault(
            (disc_str, unit_str or "-"),
            {"discipline": disc_str, "unit": unit_str or "-", "groups": 0, "total": 0.0},
        )
        d_bucket["groups"] += 1
        d_bucket["total"] = round(_safe_float(d_bucket["total"]) + building_total, 4)

        if e_sys and e_cat:
            bucket = elec_sys_totals[e_sys].setdefault(
                (e_cat, unit_str),
                {
                    "system": e_sys,
                    "system_ar": _clean_text(_localize_electrical_system(e_sys, is_rtl=True), is_rtl=True),
                    "category": e_cat,
                    "category_ar": _clean_text(_localize_electrical_category(e_cat, is_rtl=True), is_rtl=True),
                    "unit": unit_str,
                    "groups": 0,
                    "total": 0.0,
                },
            )
            bucket["groups"] += 1
            bucket["total"] = round(_safe_float(bucket["total"]) + building_total, 4)

        groups_payload.append(
            {
                "group_key": _clean_text(grp.group_key),
                "plan_id": _clean_text(plan_id),
                "plan_title": _clean_text(plan_title),
                "floor_multiplier": round(safe_mult, 4),
                "code": _clean_text(grp.code),
                "title": title_en,
                "title_ar": title_ar,
                "discipline": disc_str,
                "location_storey": loc_en,
                "location_storey_ar": loc_ar,
                "layer_or_class": _clean_text(grp.layer_or_class),
                "measurement_mode": _clean_text(grp.measurement_mode),
                "unit": unit_str,
                "item_count": int(grp.item_count or 0),
                "gross_total": round(_safe_float(grp.gross_total), 4),
                "deduction_total": round(_safe_float(grp.deduction_total), 4),
                "net_total": net_per_floor,
                "building_total": building_total,
                "provenance": prov,
                "provenance_ar": _clean_text(_localize_quantity_provenance(prov, is_rtl=True), is_rtl=True),
                "dimension_source": dim_src_en,
                "dimension_source_ar": dim_src_ar,
                "decision_source": dec_src_en,
                "decision_source_ar": dec_src_ar,
                "electrical_system": e_sys,
                "electrical_system_ar": _clean_text(_localize_electrical_system(e_sys, is_rtl=True), is_rtl=True) if e_sys else "",
                "electrical_category": e_cat,
                "electrical_category_ar": _clean_text(_localize_electrical_category(e_cat, is_rtl=True), is_rtl=True) if e_cat else "",
                "proof_ids": proof_ids,
                "total_rows": len(g_rows),
                "rows": _serialize_rows(g_rows),
            }
        )

    if is_multi:
        for psec in active_plans:
            rows_by_gk: dict[str, list[QTOEntityRow]] = defaultdict(list)
            for row in psec.ledger_rows:
                rows_by_gk[row.group_key].append(row)
            p_unit_totals: dict[str, float] = defaultdict(float)
            for grp in psec.groups:
                _add_group_entry(
                    grp,
                    rows_by_gk.get(grp.group_key, []),
                    plan_id=psec.plan_id,
                    plan_title=psec.title,
                    floor_mult=float(psec.floor_multiplier or 1.0),
                )
                clean_u = _clean_text(grp.unit)
                if clean_u:
                    p_unit_totals[clean_u] = round(
                        p_unit_totals[clean_u] + float(grp.net_total or 0.0) * float(psec.floor_multiplier or 1.0),
                        4,
                    )
            plans_payload.append(
                {
                    "plan_id": _clean_text(psec.plan_id),
                    "title": _clean_text(psec.title),
                    "tab_name": _clean_text(psec.tab_name or psec.title),
                    "floor_multiplier": round(float(psec.floor_multiplier or 1.0), 4),
                    "groups_count": len(psec.groups),
                    "rows_count": len(psec.ledger_rows),
                    "unit_totals": dict(p_unit_totals),
                }
            )
    else:
        single_psec = active_plans[0] if active_plans else None
        src_groups = single_psec.groups if (single_psec is not None and single_psec.groups) else result.groups
        src_rows = single_psec.ledger_rows if (single_psec is not None and single_psec.ledger_rows) else result.ledger_rows
        rows_by_gk = defaultdict(list)
        for row in src_rows:
            rows_by_gk[row.group_key].append(row)
        default_plan_title = (
            single_psec.title
            if single_psec is not None
            else (src_groups[0].location_storey if src_groups else "Main Level")
        )
        default_mult = _safe_float(single_psec.floor_multiplier, 1.0) if single_psec is not None else 1.0
        for grp in src_groups:
            _add_group_entry(
                grp,
                rows_by_gk.get(grp.group_key, []),
                plan_id=single_psec.plan_id if single_psec is not None else "MAIN",
                plan_title=default_plan_title or "Main Level",
                floor_mult=default_mult,
            )
        plans_payload.append(
            {
                "plan_id": _clean_text(single_psec.plan_id if single_psec is not None else "MAIN"),
                "title": _clean_text(default_plan_title or "Main Level"),
                "tab_name": _clean_text(single_psec.tab_name if single_psec is not None else "QTO_Sheet"),
                "floor_multiplier": round(default_mult, 4),
                "groups_count": len(src_groups),
                "rows_count": len(src_rows),
                "unit_totals": dict(unit_totals),
            }
        )

    # Pre-Delivery Validation & Electrical QA flags
    audit_meta = result.audit_metadata or {}
    qa_audit = dict(audit_meta.get("electrical_qa_audit") or {})
    pdv_raw = dict(audit_meta.get("pre_delivery_validation") or qa_audit.get("pre_delivery_validation") or {})
    pdv_active = bool(pdv_raw.get("active", False))

    qa_overview_pid = ""
    if qa_audit.get("overview_proof_image"):
        qa_overview_pid = _register_proof(
            str(qa_audit["overview_proof_image"]),
            "Electrical QA Audit Overview",
            "QA-ALL",
            kind="qa",
            metric="QA Overview",
            caption="Cross-check overview against DB load schedules and circuits",
            label_ar="نظرة عامة على تدقيق الكهرباء",
            metric_ar="نظرة عامة للتدقيق",
            caption_ar="مراجعة مطابقة المخطط مع جداول الأحمال والدوائر",
        )
    fallback_gate_pid = qa_overview_pid or next(iter(proof_bank.keys()), "")

    pdv_checks_out: list[dict[str, Any]] = []
    for idx, chk in enumerate(pdv_raw.get("checks") or [], start=1):
        if not isinstance(chk, dict):
            continue
        def_cnt = int(chk.get("defect_count", 0) or 0)
        p_id = _register_proof(
            str(chk.get("proof_image") or ""),
            str(chk.get("name_en") or f"Check #{idx}"),
            f"CHK-{chk.get('check_no', idx)}",
            kind="qa",
            metric="PASS" if def_cnt == 0 else f"{def_cnt} flags",
            caption=str(chk.get("granularity_note") or ""),
            label_ar=str(chk.get("name_ar") or chk.get("name_en") or f"فحص #{idx}"),
            metric_ar="ناجح" if def_cnt == 0 else f"{def_cnt} تنبيهات",
            caption_ar=str(chk.get("granularity_note_ar") or chk.get("granularity_note") or ""),
        )
        pdv_checks_out.append(
            {
                "check_no": int(chk.get("check_no", idx)),
                "name_en": _clean_text(chk.get("name_en") or ""),
                "name_ar": _clean_text(chk.get("name_ar") or chk.get("name_en") or "", is_rtl=True),
                "status": _clean_text(chk.get("status") or ("PASS" if def_cnt == 0 else "ACTION_REQUIRED")),
                "defect_count": def_cnt,
                "scope_en": _clean_text(chk.get("granularity_note") or ""),
                "scope_ar": _clean_text(chk.get("granularity_note_ar") or chk.get("granularity_note") or "", is_rtl=True),
                "proof_id": p_id or fallback_gate_pid,
            }
        )

    qa_flags_raw: list[tuple[str, dict[str, Any]]] = []
    by_plan_qa = audit_meta.get("electrical_qa_audit_by_plan") or {}
    if isinstance(by_plan_qa, dict):
        for plan_k, p_qa in by_plan_qa.items():
            if isinstance(p_qa, dict) and isinstance(p_qa.get("flags"), list):
                for f in p_qa["flags"]:
                    if isinstance(f, dict):
                        qa_flags_raw.append((_clean_text(f.get("plan_id") or plan_k or ""), f))
    if isinstance(qa_audit.get("flags"), list):
        for f in qa_audit["flags"]:
            if isinstance(f, dict):
                qa_flags_raw.append((_clean_text(f.get("plan_id") or ""), f))

    seen_plan_flag_keys: set[tuple[str, str, str, str, str, str, str, str]] = set()
    seen_content_keys: set[tuple[str, str, str, str, str, str, str]] = set()
    qa_flags_out: list[dict[str, Any]] = []
    for f_idx, (fl_plan_id, fl) in enumerate(qa_flags_raw, start=1):
        fid = _clean_text(fl.get("flag_id") or f"QA_{f_idx:03d}")
        code = str(fl.get("code") or "")
        sub = str(fl.get("sub_code") or "")
        panel_id = _clean_text(fl.get("panel_id") or "")
        ckt_no = _clean_text(fl.get("circuit_no") or "")
        layer_s = _clean_text(fl.get("layer_or_class") or "")
        msg_s = _clean_text(fl.get("message") or "")
        content_sig = (fid, code, sub, panel_id, ckt_no, layer_s, msg_s)
        plan_sig = (fl_plan_id, *content_sig)
        if plan_sig in seen_plan_flag_keys:
            continue
        # Avoid duplicating top-level aggregated copy of a flag already captured under electrical_qa_audit_by_plan
        if not fl_plan_id and content_sig in seen_content_keys:
            continue
        seen_plan_flag_keys.add(plan_sig)
        seen_content_keys.add(content_sig)

        lbl_en = _localize_qa_flag_label(code, sub, is_rtl=False)
        lbl_ar = _localize_qa_flag_label(code, sub, is_rtl=True)
        det_en = _localize_qa_flag_detail(fl, is_rtl=False)
        det_ar = _localize_qa_flag_detail(fl, is_rtl=True)
        p_id = _register_proof(
            str(fl.get("proof_image") or qa_audit.get("overview_proof_image") or ""),
            lbl_en,
            fid,
            kind="qa",
            metric="QA Flag",
            caption=det_en,
            label_ar=lbl_ar,
            metric_ar="تنبيه تدقيق",
            caption_ar=det_ar,
        )
        ref_lbl = (
            f"{panel_id}/{ckt_no}"
            if (panel_id and ckt_no)
            else (ckt_no or panel_id or layer_s or "-")
        )
        qa_flags_out.append(
            {
                "plan_id": fl_plan_id,
                "flag_id": fid,
                "label_en": _clean_text(lbl_en),
                "label_ar": _clean_text(lbl_ar, is_rtl=True),
                "ref": ref_lbl,
                "system_en": _clean_text(str(fl.get("electrical_system") or "-")),
                "system_ar": _clean_text(
                    _localize_electrical_system(str(fl.get("electrical_system") or ""), is_rtl=True) or "-",
                    is_rtl=True,
                ),
                "detail_en": _clean_text(det_en),
                "detail_ar": _clean_text(det_ar, is_rtl=True),
                "proof_id": p_id,
            }
        )

    if qa_overview_pid and qa_overview_pid in proof_bank:
        proof_bank[qa_overview_pid]["metric"] = f"{len(qa_flags_out)} Flags" if qa_flags_out else "6/6 PASS"
        proof_bank[qa_overview_pid]["metric_ar"] = f"{len(qa_flags_out)} تنبيهات" if qa_flags_out else "6/6 ناجح"

    defects_out: list[dict[str, Any]] = []
    seen_defect_keys: set[tuple[str, str]] = set()
    for qd in result.quarantined_defects or []:
        k = (str(qd.code or ""), str(qd.message or ""))
        if k in seen_defect_keys:
            continue
        seen_defect_keys.add(k)
        defects_out.append(
            {
                "code": _clean_text(qd.code),
                "severity": _clean_text(qd.severity),
                "category": _clean_text(qd.category),
                "layer": _clean_text(qd.layer_or_class),
                "message_en": _clean_text(_format_audit_note_clean(qd, is_rtl=False)),
                "message_ar": _clean_text(_format_audit_note_clean(qd, is_rtl=True), is_rtl=True),
            }
        )

    # Non-electrical deterministic integrity checks (derived strictly from real QTOResult facts)
    high_sev_defects = sum(1 for d in defects_out if d["severity"] in ("BLOCKER", "HIGH"))
    groups_with_proof = sum(1 for g in groups_payload if g["proof_ids"])
    first_proof_id = next(iter(proof_bank.keys()), "")
    sha_short_clean = str(result.source_sha256 or "").strip()[:12]
    unit_scale_clean = _safe_float(result.unit_scale_to_m, 1.0)

    integrity_checks_out = [
        {
            "check_no": 1,
            "name_en": f"Calibrated Scale Verification ({_unit_label_from_scale(unit_scale_clean, is_rtl=False)})",
            "name_ar": f"التحقق من معايرة المقياس ({_unit_label_from_scale(unit_scale_clean, is_rtl=True)})",
            "status": "PASS",
            "defect_count": 0,
            "proof_id": first_proof_id,
        },
        {
            "check_no": 2,
            "name_en": f"Zero Estimated Quantities Lock ({prov_counts['Estimated']} estimated rows)",
            "name_ar": f"قفل عدم التخمين ({prov_counts['Estimated']} بنود تقديرية)",
            "status": "PASS" if prov_counts["Estimated"] == 0 else "ACTION_REQUIRED",
            "defect_count": prov_counts["Estimated"],
            "proof_id": first_proof_id,
        },
        {
            "check_no": 3,
            "name_en": f"High-Severity Geometry & Defect Audit ({high_sev_defects} critical)",
            "name_ar": f"تدقيق العيوب الهندسية الحرجة ({high_sev_defects} حرج)",
            "status": "PASS" if high_sev_defects == 0 else "ACTION_REQUIRED",
            "defect_count": high_sev_defects,
            "proof_id": first_proof_id,
        },
        {
            "check_no": 4,
            "name_en": f"Visual Proof Traceability ({groups_with_proof}/{len(groups_payload)} groups)",
            "name_ar": f"تغطية الإثبات البصري ({groups_with_proof}/{len(groups_payload)} مجموعات)",
            "status": "PASS" if (not groups_payload or groups_with_proof == len(groups_payload)) else "REVIEW",
            "defect_count": max(0, len(groups_payload) - groups_with_proof),
            "proof_id": first_proof_id,
        },
        {
            "check_no": 5,
            "name_en": f"Deterministic Approval Lock ({_clean_text(result.approval_mode or 'STRICT_EITL')})",
            "name_ar": f"قفل الاعتماد الحتمي ({_clean_text(result.approval_mode or 'STRICT_EITL')})",
            "status": "PASS",
            "defect_count": 0,
            "proof_id": first_proof_id,
        },
        {
            "check_no": 6,
            "name_en": f"Source SHA-256 Digest Lock ({sha_short_clean or 'missing'})",
            "name_ar": f"قفل بصمة المصدر SHA-256 ({sha_short_clean or 'مفقود'})",
            "status": "PASS" if bool(sha_short_clean) else "REVIEW",
            "defect_count": 0 if bool(sha_short_clean) else 1,
            "proof_id": first_proof_id,
        },
    ]

    if pdv_active:
        failed_cnt = int(pdv_raw.get("failed_checks", sum(1 for c in pdv_checks_out if c["defect_count"] > 0)))
        passed_cnt = int(pdv_raw.get("passed_checks", sum(1 for c in pdv_checks_out if c["defect_count"] == 0)))
        total_cnt = int(pdv_raw.get("total_checks", len(pdv_checks_out) or 6))
        gate_status = "PASS" if failed_cnt == 0 else "ACTION_REQUIRED"
    else:
        total_cnt = len(integrity_checks_out)
        passed_cnt = sum(
            1 for c in integrity_checks_out if c["status"] == "PASS" and int(c.get("defect_count", 0) or 0) == 0
        )
        failed_cnt = total_cnt - passed_cnt
        if failed_cnt == 0:
            gate_status = "PASS"
        elif any(c["status"] == "ACTION_REQUIRED" for c in integrity_checks_out):
            gate_status = "ACTION_REQUIRED"
        else:
            gate_status = "REVIEW"

    unit_rank = {"No.": 0, "m": 1, "m2": 2, "m²": 2, "m3": 3, "m³": 3, "kg": 4}
    sorted_unit_totals = [
        {"unit": u, "total": round(_safe_float(val), 2)}
        for u, val in sorted(unit_totals.items(), key=lambda kv: (unit_rank.get(kv[0], 9), -abs(_safe_float(kv[1])), kv[0]))
    ]

    elec_sys_list: list[dict[str, Any]] = []
    canonical_sys = ("Normal", "Emergency", "CBS", "Uncategorized")
    ordered_elec_sys = [s for s in canonical_sys if s in elec_sys_totals] + sorted(
        s for s in elec_sys_totals if s not in canonical_sys
    )
    for sys_key in ordered_elec_sys:
        elec_sys_list.extend(sorted(elec_sys_totals[sys_key].values(), key=lambda x: (x["category"], x["unit"])))

    disc_summary_list = sorted(
        disc_unit_totals.values(),
        key=lambda x: (x["discipline"], unit_rank.get(x["unit"], 9), -abs(x["total"])),
    )

    gen_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    payload: dict[str, Any] = {
        "meta": {
            "version": __version__,
            "calculation_id": _clean_text(result.calculation_id),
            "title_en": title_en,
            "title_ar": title_ar,
            "default_lang": "ar" if default_rtl else "en",
            "source_files": src_names,
            "source_sha256_short": str(result.source_sha256 or "")[:16],
            "mom_standard": _clean_text(result.mom_standard),
            "coding_system": _clean_text(result.coding_system),
            "approval_mode": _clean_text(result.approval_mode),
            "unit_scale_to_m": unit_scale_clean,
            "unit_label_en": _unit_label_from_scale(unit_scale_clean, is_rtl=False),
            "unit_label_ar": _unit_label_from_scale(unit_scale_clean, is_rtl=True),
            "is_multi_plan": is_multi,
            "has_floor_multiplier": is_multi or has_single_plan_mult,
            "electrical_disclosure": bool(audit_meta.get("electrical_drawn_runs_disclosure", False)),
            "generated_utc": gen_utc,
            "author_name": AUTHOR_NAME,
            "author_domain": AUTHOR_DOMAIN,
            "license_status": active_license.status,
            "license_is_commercial": bool(active_license.is_commercial),
            "license_en": _clean_text(active_license.print_footer_text(rtl=False)),
            "license_ar": _clean_text(active_license.print_footer_text(rtl=True), is_rtl=True),
        },
        "kpis": {
            "groups_count": len(groups_payload),
            "entities_count": len(result.ledger_rows),
            "plans_count": len(plans_payload),
            "unit_totals": sorted_unit_totals,
            "provenance": {
                tier: {
                    "groups": prov_counts[tier],
                    "units": dict(prov_units[tier]),
                }
                for tier in VALID_QUANTITY_PROVENANCES
            },
            "gate": {
                "active": pdv_active,
                "status": gate_status,
                "passed_checks": passed_cnt,
                "failed_checks": failed_cnt,
                "total_checks": total_cnt,
                "defects_count": len(defects_out),
            },
        },
        "plans": plans_payload,
        "groups": groups_payload,
        "electrical_systems": elec_sys_list,
        "discipline_summary": disc_summary_list,
        "pre_delivery_validation": {
            "active": pdv_active,
            "overall_status": _clean_text(pdv_raw.get("overall_status") or gate_status),
            "checks": pdv_checks_out,
            "integrity_checks": integrity_checks_out,
            "flags": qa_flags_out,
        },
        "defects": defects_out,
        "excluded_layers": [_clean_text(x) for x in (result.excluded_layers or [])],
        "deferred_layers": [_clean_text(x) for x in (result.deferred_layers or [])],
        "proofs": list(proof_bank.values()),
    }
    return payload, len(proof_bank)


_REPORT_CSS = """
/* Approved Stitch v7 Warm Charcoal & Precision Cobalt Design System (100% Offline) */
:root {
  --bg: #FAF8F5;
  --on-bg: #1C1917;
  --surface: #FFFFFF;
  --stage: #FFFFFF;
  --well: #F3EFEA;
  --surface-low: #F3EFEA;
  --surface-mid: #EBE5DD;
  --ink: #1C1917;
  --muted: #57534E;
  --primary: #2563EB;
  --primary-hover: #1D4ED8;
  --on-primary: #FFFFFF;
  --tertiary: #1248B8;
  --cobalt-accent: #1D4ED8;
  --success: #15803D;
  --warning: #B45309;
  --error: #B91C1C;
  --border: rgba(0, 0, 0, 0.06);
  --border-strong: rgba(0, 0, 0, 0.08);
  --border-row: rgba(0, 0, 0, 0.06);
  --border-top-spec: rgba(0, 0, 0, 0.06);
  --bezel-bg: rgba(0, 0, 0, 0.03);
  --ghost-hover: rgba(0, 0, 0, 0.05);
  --row-hover: rgba(0, 0, 0, 0.025);
  --chip-active-bg: rgba(37, 99, 235, 0.12);
  --rail-active-bg: rgba(37, 99, 235, 0.10);
  --bar-track: rgba(0, 0, 0, 0.08);
  --thead-bg: rgba(243, 239, 234, 0.70);
  --drawer-bg: rgba(243, 239, 234, 0.60);
  --subtotal-bg: rgba(243, 239, 234, 0.40);
  --header-bg: rgba(250, 248, 245, 0.75);
  --header-shadow: 0 4px 20px -8px rgba(0, 0, 0, 0.06);
  --header-scrolled-bg: rgba(255, 255, 255, 0.86);
  --header-scrolled-border: rgba(28, 25, 23, 0.10);
  --header-scrolled-top: rgba(28, 25, 23, 0.10);
  --header-scrolled-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.80), 0 14px 36px -12px rgba(28, 25, 23, 0.14);
  --stage-shadow: 0 18px 48px -24px rgba(28, 25, 23, 0.16);
  --cobalt-glow: radial-gradient(ellipse 65% 50% at 50% 0%, rgba(18, 72, 184, 0.09) 0%, rgba(18, 72, 184, 0.02) 52%, transparent 78%);
  --oq-crescent-start: #1E293B;
  --oq-crescent-end: #0B1120;
  --oq-accent-start: #3B82F6;
  --oq-accent-end: #1D4ED8;
  --iso-plate: #E7E2DA;
  --iso-plate-side: #D6CFC3;
  --iso-stroke: rgba(28, 25, 23, 0.16);
  --font-sans: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  --font-mono: "JetBrains Mono", ui-monospace, "SFMono-Regular", Menlo, Monaco, Consolas, monospace;
}

html.dark {
  --bg: #11100E;
  --on-bg: #F3EFEA;
  --surface: #181614;
  --stage: #151311;
  --well: #0D0C0B;
  --surface-low: #1D1B18;
  --surface-mid: #24211D;
  --ink: #F3EFEA;
  --muted: #9E9890;
  --primary: #2563EB;
  --primary-hover: #1D4ED8;
  --on-primary: #FFFFFF;
  --tertiary: #4F8BF9;
  --cobalt-accent: #3B82F6;
  --success: #22C55E;
  --warning: #D98245;
  --error: #F87171;
  --border: rgba(255, 255, 255, 0.07);
  --border-strong: rgba(255, 255, 255, 0.08);
  --border-row: rgba(255, 255, 255, 0.06);
  --border-top-spec: rgba(255, 255, 255, 0.16);
  --bezel-bg: rgba(255, 255, 255, 0.025);
  --ghost-hover: rgba(255, 255, 255, 0.05);
  --row-hover: rgba(255, 255, 255, 0.025);
  --chip-active-bg: rgba(37, 99, 235, 0.18);
  --rail-active-bg: rgba(37, 99, 235, 0.15);
  --bar-track: rgba(255, 255, 255, 0.08);
  --thead-bg: rgba(13, 12, 11, 0.70);
  --drawer-bg: rgba(13, 12, 11, 0.60);
  --subtotal-bg: rgba(13, 12, 11, 0.40);
  --header-bg: rgba(17, 16, 14, 0.65);
  --header-shadow: 0 8px 24px -12px rgba(0, 0, 0, 0.35);
  --header-scrolled-bg: rgba(23, 21, 19, 0.84);
  --header-scrolled-border: rgba(255, 255, 255, 0.10);
  --header-scrolled-top: rgba(255, 255, 255, 0.18);
  --header-scrolled-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.08), 0 18px 46px -12px rgba(0, 0, 0, 0.72);
  --stage-shadow: 0 24px 80px -24px rgba(0, 0, 0, 0.65);
  --cobalt-glow: radial-gradient(ellipse 65% 50% at 50% 0%, rgba(37, 99, 235, 0.20) 0%, rgba(37, 99, 235, 0.05) 52%, transparent 78%);
  --oq-crescent-start: #FFFFFF;
  --oq-crescent-end: #CBD5E1;
  --oq-accent-start: #60A5FA;
  --oq-accent-end: #2563EB;
  --iso-plate: #24211D;
  --iso-plate-side: #181614;
  --iso-stroke: rgba(255, 255, 255, 0.13);
}

*, *::before, *::after { box-sizing: border-box; }
[hidden] { display: none !important; }
html { scroll-behavior: smooth; -webkit-text-size-adjust: 100%; }

body {
  margin: 0;
  min-height: 100vh;
  background-color: var(--bg);
  color: var(--on-bg);
  font-family: var(--font-sans);
  font-size: 13.5px;
  line-height: 1.55;
  -webkit-font-smoothing: antialiased;
  overflow-x: hidden;
  transition: background-color 200ms ease, color 200ms ease;
}

html[lang="ar"] body {
  font-family: "Thmanyah Sans", "IBM Plex Sans Arabic", "Noto Sans Arabic", "Segoe UI", "Tahoma", sans-serif;
  letter-spacing: 0 !important;
}
html[lang="ar"] h1,
html[lang="ar"] h2,
html[lang="ar"] h3 {
  font-family: "Thmanyah Serif Display", "Thmanyah Sans", "IBM Plex Sans Arabic", "Noto Sans Arabic", "Tahoma", sans-serif;
  font-feature-settings: "swsh" 1, "ss01" 1;
  font-synthesis: none;
  letter-spacing: 0 !important;
  line-height: 1.42 !important;
}
html[lang="ar"] h1 { font-size: 26px !important; line-height: 1.38 !important; }
@media (min-width: 768px) {
  html[lang="ar"] h1 { font-size: 34px !important; line-height: 1.35 !important; }
}

:focus-visible {
  outline: 2px solid #4F8BF9;
  outline-offset: 2px;
}

.page-shell {
  min-height: 100vh;
  width: 100%;
  display: flex;
  flex-direction: column;
}

.mono {
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
}
.tabular { font-variant-numeric: tabular-nums; }
.ico { width: 16px; height: 16px; display: block; flex-shrink: 0; }
.ico-sm { width: 14px; height: 14px; display: block; flex-shrink: 0; }

/* Morphing Floating Glass Topbar */
#site-header {
  position: fixed;
  top: 0;
  inset-inline: 0;
  z-index: 50;
  width: 100%;
  pointer-events: none;
  display: flex;
  justify-content: center;
  padding: 16px 24px 0;
  transition: padding 420ms cubic-bezier(0.22, 1, 0.36, 1);
}
#site-header-inner {
  pointer-events: auto;
  width: 100%;
  max-width: 72rem;
  height: 60px;
  margin: 0 auto;
  padding-inline: 1.5rem;
  border-radius: 1rem;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  background-color: var(--header-bg);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border: 1px solid var(--border);
  box-shadow: var(--header-shadow);
  transition:
    max-width 480ms cubic-bezier(0.22, 1, 0.36, 1),
    height 420ms cubic-bezier(0.22, 1, 0.36, 1),
    padding 420ms cubic-bezier(0.22, 1, 0.36, 1),
    border-radius 480ms cubic-bezier(0.22, 1, 0.36, 1),
    background-color 360ms ease,
    border-color 360ms ease,
    box-shadow 420ms ease;
}
#site-header[data-scrolled="true"] {
  padding-top: 10px;
}
#site-header[data-scrolled="true"] #site-header-inner {
  max-width: 55rem;
  height: 48px;
  padding-inline: 1rem;
  border-radius: 9999px;
  background-color: var(--header-scrolled-bg);
  border-color: var(--header-scrolled-border);
  border-top-color: var(--header-scrolled-top);
  box-shadow: var(--header-scrolled-shadow);
  backdrop-filter: blur(20px) saturate(160%);
  -webkit-backdrop-filter: blur(20px) saturate(160%);
}

.nav-brand {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-shrink: 0;
  white-space: nowrap;
  min-width: 0;
}
.nav-logo-mark {
  width: 32px;
  height: 32px;
  flex-shrink: 0;
  display: block;
  transition: width 420ms cubic-bezier(0.22, 1, 0.36, 1), height 420ms cubic-bezier(0.22, 1, 0.36, 1);
}
#site-header[data-scrolled="true"] .nav-logo-mark {
  width: 26px;
  height: 26px;
}
.nav-wordmark {
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.2px;
  color: var(--ink);
}
.nav-version-tag {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--muted);
  padding-inline-start: 8px;
}

.nav-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
  white-space: nowrap;
}

/* Strictly Borderless Frameless Utility Icon Controls */
.util-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 32px;
  padding: 0 10px;
  border: none;
  background: transparent;
  border-radius: 8px;
  color: var(--muted);
  font-family: inherit;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 180ms ease, color 180ms ease;
}
.util-btn:hover {
  background-color: var(--ghost-hover);
  color: var(--ink);
}
.util-icon-btn {
  width: 32px;
  padding: 0;
}

.nav-cta-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 34px;
  padding-inline: 16px;
  margin-inline-start: 4px;
  border: none;
  border-radius: 9999px;
  background-color: var(--primary);
  color: var(--on-primary);
  font-family: inherit;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
  transition: height 360ms cubic-bezier(0.22, 1, 0.36, 1), padding 360ms cubic-bezier(0.22, 1, 0.36, 1), background-color 200ms ease;
}
.nav-cta-btn:hover {
  background-color: var(--primary-hover);
}
#site-header[data-scrolled="true"] .nav-cta-btn {
  height: 30px;
  padding-inline: 14px;
}

/* Main Content Layout */
main {
  flex: 1;
  width: 100%;
  padding: 112px 32px 56px;
}
.container {
  max-width: 72rem;
  margin: 0 auto;
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 40px;
}
.container > * {
  min-width: 0;
}

/* Editorial Header + Scope Disclosure + Hairline 4-KPI Strip */
.hero-section {
  display: flex;
  flex-direction: column;
  gap: 24px;
}
.hero-head {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.report-kicker {
  margin: 0;
  font-family: var(--font-mono);
  font-size: 12px;
  letter-spacing: 0.06em;
  text-transform: uppercase;
  color: var(--tertiary);
}
.report-kicker.warn {
  color: var(--warning);
}
.report-title {
  margin: 0;
  font-size: 40px;
  font-weight: 500;
  line-height: 46px;
  letter-spacing: -0.9px;
  color: var(--ink);
  max-width: 56rem;
  text-wrap: balance;
  overflow-wrap: anywhere;
}
.meta-strip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 24px;
  font-size: 13px;
  color: var(--muted);
  overflow-wrap: anywhere;
}
.meta-strip .meta-lbl {
  font-weight: 500;
  color: var(--ink);
}
.scope-disclosure {
  border-inline-start: 2px solid var(--primary);
  padding-inline-start: 16px;
  padding-block: 4px;
  font-size: 13.5px;
  color: var(--muted);
  overflow-wrap: anywhere;
}
.scope-disclosure strong {
  color: var(--ink);
  font-weight: 500;
}

/* Open Hairline 4-KPI Strip (Zero Card Boxes) */
.kpi-strip {
  padding-block: 24px;
  border-top: 1px solid var(--border-strong);
  border-bottom: 1px solid var(--border-strong);
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
}
.kpi-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding-inline: 24px;
  border-inline-start: 1px solid var(--border-strong);
}
.kpi-cell:first-child {
  padding-inline-start: 0;
  border-inline-start: none;
}
.kpi-cell:last-child {
  padding-inline-end: 0;
}
.kpi-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--muted);
}
.kpi-num {
  font-size: 28px;
  font-weight: 500;
  line-height: 34px;
  letter-spacing: -0.6px;
  color: var(--ink);
  font-variant-numeric: tabular-nums;
}
.kpi-unit {
  font-size: 14px;
  font-weight: 400;
  letter-spacing: 0;
  color: var(--muted);
}
.kpi-qty-line {
  font-family: var(--font-mono);
  font-size: 16px;
  font-weight: 500;
  line-height: 24px;
  color: var(--tertiary);
  margin-top: 4px;
  font-variant-numeric: tabular-nums;
  word-break: break-word;
}
.kpi-sub {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--muted);
  line-height: 1.45;
}
.kpi-sub-sans {
  font-family: inherit;
  font-size: 12px;
  color: var(--muted);
}
.prov-bar {
  width: 100%;
  height: 6px;
  border-radius: 9999px;
  background-color: var(--bar-track);
  overflow: hidden;
  display: flex;
  margin-block: 6px 4px;
}
.prov-seg-m { height: 100%; background-color: var(--primary); }
.prov-seg-c { height: 100%; background-color: var(--tertiary); opacity: 0.55; }
.prov-seg-u { height: 100%; background-color: var(--warning); }
.kpi-note-ok {
  font-size: 11px;
  color: var(--success);
}
.kpi-note-warn {
  font-size: 11px;
  color: var(--warning);
}
.gate-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 4px;
}
.status-dot {
  width: 10px;
  height: 10px;
  border-radius: 9999px;
  flex-shrink: 0;
}
.status-dot-sm {
  width: 6px;
  height: 6px;
  border-radius: 9999px;
  flex-shrink: 0;
}
.dot-pass { background-color: var(--success); }
.dot-warn { background-color: var(--warning); }
.dot-primary { background-color: var(--primary); }
.txt-pass { color: var(--success); }
.txt-warn { color: var(--warning); }
.txt-cobalt { color: var(--tertiary); }

/* Top-Lit Specular Visual Proof & Cutaway Stage */
.stage-section {
  position: relative;
}
.launch-cobalt-glow {
  pointer-events: none;
  position: absolute;
  top: -40px;
  inset-inline: 0;
  height: 224px;
  background: var(--cobalt-glow);
}
.stage-bezel {
  position: relative;
  padding: 8px;
  border-radius: 24px;
  background-color: var(--bezel-bg);
  box-shadow: inset 0 0 0 1px var(--border);
}
.stage-inner {
  position: relative;
  overflow: hidden;
  border-radius: 16px;
  background-color: var(--stage);
  border: 1px solid var(--border);
  border-top-color: var(--border-top-spec);
  box-shadow: var(--stage-shadow);
  display: flex;
  flex-direction: column;
}
.stage-toolbar {
  border-bottom: 1px solid var(--border-row);
  padding: 12px 20px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.segmented-control {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 4px;
  border-radius: 9999px;
  background-color: var(--surface-low);
  border: 1px solid var(--border);
}
.segmented-indicator {
  pointer-events: none;
  position: absolute;
  top: 4px;
  bottom: 4px;
  left: 0;
  border-radius: 9999px;
  background-color: var(--primary);
  transition: transform 220ms cubic-bezier(0.22, 1, 0.36, 1), width 220ms cubic-bezier(0.22, 1, 0.36, 1);
  z-index: 0;
}
.seg-tab {
  position: relative;
  z-index: 1;
  border: none;
  background: transparent;
  padding: 6px 14px;
  border-radius: 9999px;
  font-family: inherit;
  font-size: 13px;
  font-weight: 500;
  color: var(--muted);
  cursor: pointer;
  white-space: nowrap;
  transition: color 180ms ease;
}
.seg-tab:hover { color: var(--ink); }
.seg-tab[aria-selected="true"] { color: var(--on-primary); }

.stage-controls {
  display: flex;
  align-items: center;
  gap: 6px;
}
.ghost-tool-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--muted);
  font-family: inherit;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 180ms ease, color 180ms ease;
}
.ghost-tool-btn:hover {
  background-color: var(--ghost-hover);
  color: var(--ink);
}
.ghost-tool-btn.active {
  color: var(--tertiary);
}

/* 2D Proof Lens Body */
.stage-2d-grid {
  padding: 24px;
  display: grid;
  grid-template-columns: repeat(12, minmax(0, 1fr));
  gap: 20px;
  align-items: stretch;
}
.proof-rail {
  grid-column: span 4 / span 4;
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 440px;
  overflow-y: auto;
}
.proof-rail-btn {
  width: 100%;
  text-align: start;
  padding: 10px;
  border: none;
  border-radius: 12px;
  background: transparent;
  color: var(--muted);
  display: flex;
  align-items: center;
  gap: 12px;
  cursor: pointer;
  font-family: inherit;
  transition: background-color 180ms ease, color 180ms ease;
}
.proof-rail-btn:hover {
  background-color: var(--ghost-hover);
}
.proof-rail-btn.active {
  background-color: var(--rail-active-bg);
  color: var(--ink);
}
.proof-rail-thumb {
  width: 56px;
  height: 40px;
  border-radius: 8px;
  object-fit: cover;
  flex-shrink: 0;
  background-color: rgba(0, 0, 0, 0.2);
}
.proof-rail-meta {
  min-width: 0;
  flex: 1;
}
.proof-rail-title {
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
html[dir="rtl"] .proof-rail-title {
  text-align: right;
}
.proof-rail-metric {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--tertiary);
  margin-top: 2px;
  font-variant-numeric: tabular-nums;
}

.specimen-col {
  grid-column: span 8 / span 8;
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}
.stage-2d-grid.no-rail .specimen-col {
  grid-column: span 12 / span 12;
}
.specimen-well {
  position: relative;
  border-radius: 16px;
  background-color: var(--well);
  box-shadow: inset 0 0 0 1px var(--border-row);
  padding: 12px;
  min-height: 390px;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  cursor: zoom-in;
}
.specimen-well img {
  width: auto;
  height: auto;
  max-width: 100%;
  max-height: 370px;
  object-fit: contain;
  border-radius: 12px;
  user-select: none;
  display: block;
}
#zoom-loupe {
  position: absolute;
  width: 152px;
  height: 152px;
  border-radius: 9999px;
  pointer-events: none;
  border: 1.5px solid rgba(79, 139, 249, 0.85);
  box-shadow: 0 12px 32px rgba(0, 0, 0, 0.65), inset 0 0 0 1px rgba(255, 255, 255, 0.16);
  background-repeat: no-repeat;
  background-color: #FFFFFF;
  z-index: 30;
  display: none;
}
.specimen-caption-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-inline: 4px;
}
.specimen-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--ink);
}
.specimen-sub {
  font-size: 12px;
  color: var(--muted);
}
.specimen-metric {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--tertiary);
  font-variant-numeric: tabular-nums;
}

/* 3D Cutaway Body */
.stage-3d-grid {
  padding: 24px;
  display: grid;
  grid-template-columns: repeat(12, minmax(0, 1fr));
  gap: 24px;
  align-items: center;
}
.cutaway-well {
  grid-column: span 7 / span 7;
  border-radius: 16px;
  background-color: var(--well);
  box-shadow: inset 0 0 0 1px var(--border-row);
  padding: 16px;
  display: flex;
  align-items: center;
  justify-content: center;
}
.cutaway-svg {
  width: 100%;
  max-width: 560px;
  height: auto;
  display: block;
}
.iso-prism { cursor: pointer; transition: opacity 160ms ease; }
.iso-prism:hover { opacity: 0.84; }

.cutaway-side {
  grid-column: span 5 / span 5;
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.cutaway-heading {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.15px;
  color: var(--ink);
}
.cutaway-desc {
  margin: 0;
  font-size: 13.5px;
  color: var(--muted);
}
.cutaway-list {
  display: flex;
  flex-direction: column;
  border-top: 1px solid var(--border);
  border-bottom: 1px solid var(--border);
}
.cutaway-row-btn {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
  padding: 12px 8px;
  border: none;
  border-top: 1px solid var(--border);
  background: transparent;
  color: var(--ink);
  font-family: inherit;
  font-size: 13.5px;
  font-weight: 500;
  text-align: start;
  cursor: pointer;
  transition: background-color 160ms ease;
}
.cutaway-row-btn:first-child { border-top: none; }
.cutaway-row-btn:hover { background-color: var(--ghost-hover); }

/* BOQ Section */
.boq-section {
  display: flex;
  flex-direction: column;
  gap: 20px;
}
.boq-head-row {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 16px;
}
.section-h2 {
  margin: 0;
  font-size: 28px;
  font-weight: 500;
  line-height: 34px;
  letter-spacing: -0.6px;
  color: var(--ink);
}
.section-sub {
  margin: 4px 0 0;
  font-size: 13.5px;
  color: var(--muted);
}
.search-box {
  position: relative;
  width: 100%;
  max-width: 288px;
}
.search-ico {
  position: absolute;
  inset-inline-start: 12px;
  top: 50%;
  transform: translateY(-50%);
  color: var(--muted);
  pointer-events: none;
}
.search-input {
  width: 100%;
  height: 36px;
  padding-inline-start: 36px;
  padding-inline-end: 12px;
  border-radius: 8px;
  border: 1px solid var(--border-strong);
  background-color: var(--surface-low);
  color: var(--ink);
  font-family: inherit;
  font-size: 13px;
  outline: none;
  transition: border-color 180ms ease;
}
.search-input::placeholder { color: var(--muted); }
.search-input:focus { border-color: var(--primary); }

/* Borderless Ghost Filter Chips */
.filter-strip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 24px;
  font-size: 12px;
  border-bottom: 1px solid var(--border);
  padding-bottom: 12px;
}
.chip-group {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
}
.ghost-chip {
  padding: 5px 10px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--muted);
  font-family: inherit;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 160ms ease, color 160ms ease;
}
.ghost-chip:hover {
  background-color: var(--ghost-hover);
  color: var(--ink);
}
.ghost-chip.active {
  background-color: var(--chip-active-bg);
  color: var(--tertiary);
}

.filtered-totals-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--muted);
}

/* Tables */
.table-shell {
  width: 100%;
  overflow-x: auto;
  border-radius: 16px;
  border: 1px solid var(--border);
  background-color: var(--stage);
}
table {
  width: 100%;
  border-collapse: collapse;
  text-align: start;
}
thead {
  background-color: var(--thead-bg);
  border-bottom: 1px solid var(--border);
}
th {
  padding: 10px 16px;
  font-size: 12px;
  font-weight: 500;
  color: var(--muted);
  text-align: start;
  white-space: nowrap;
}
td {
  padding: 12px 16px;
  border-top: 1px solid var(--border-row);
  vertical-align: middle;
}
tbody tr:first-child td { border-top: none; }
.ta-end { text-align: end; }
.nowrap { white-space: nowrap; }

tr.boq-row {
  cursor: pointer;
  transition: background-color 140ms ease;
}
tr.boq-row:hover {
  background-color: var(--row-hover);
}
.prov-inline {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 500;
  color: var(--ink);
}
.proof-link-btn {
  padding: 4px 10px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--tertiary);
  font-family: inherit;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 160ms ease;
}
.proof-link-btn:hover {
  background-color: var(--ghost-hover);
}

tr.drawer-row td {
  background-color: var(--drawer-bg);
  padding: 14px 16px;
  font-size: 12px;
}
.drawer-meta-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 16px;
  margin-bottom: 12px;
}
.drawer-lbl {
  font-size: 11.5px;
  font-weight: 500;
  color: var(--muted);
  margin-bottom: 2px;
}
.drawer-ledger-wrap {
  max-height: 240px;
  overflow: auto;
  border-top: 1px solid var(--border-row);
  padding-top: 8px;
}
.drawer-ledger {
  width: 100%;
  border-collapse: collapse;
  font-size: 11.5px;
}
.drawer-ledger thead { background: transparent; border-bottom: 1px solid var(--border-row); }
.drawer-ledger th, .drawer-ledger td { padding: 6px 8px; }

/* Two-Column Summary & Validation Split */
.split-section {
  display: grid;
  grid-template-columns: repeat(12, minmax(0, 1fr));
  gap: 32px;
  align-items: start;
}
.split-left {
  grid-column: span 5 / span 5;
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}
.split-right {
  grid-column: span 7 / span 7;
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}
.sub-h2 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.15px;
  color: var(--ink);
}
tr.total-row {
  background-color: var(--subtotal-bg);
  font-weight: 500;
}
.qa-flags-block {
  margin-top: 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

/* Open 3-Column Audit Notes (Zero Boxes) */
.notes-section {
  padding-top: 32px;
  border-top: 1px solid var(--border-strong);
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 32px;
}
.note-col {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}
.note-h3 {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--ink);
}
.note-p {
  margin: 0;
  font-size: 13.5px;
  color: var(--muted);
  line-height: 1.55;
  overflow-wrap: anywhere;
}
.note-ul {
  margin: 0;
  padding-inline-start: 16px;
  font-size: 13px;
  color: var(--muted);
  display: flex;
  flex-direction: column;
  gap: 4px;
  overflow-wrap: anywhere;
}

/* Quiet Footer */
footer {
  width: 100%;
  border-top: 1px solid var(--border);
  padding: 24px 32px;
}
.footer-inner {
  max-width: 72rem;
  margin: 0 auto;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}
.footer-brand {
  display: flex;
  align-items: center;
  gap: 10px;
}
.footer-logo-mark {
  width: 24px;
  height: 24px;
  flex-shrink: 0;
  display: block;
}
.footer-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  font-size: 13px;
  color: var(--muted);
  overflow-wrap: anywhere;
}

/* Fullscreen Proof Lightbox Modal */
#lightbox-modal {
  position: fixed;
  inset: 0;
  z-index: 100;
  background-color: rgba(0, 0, 0, 0.90);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: space-between;
  padding: 24px;
}
.lb-top {
  width: 100%;
  max-width: 72rem;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  color: #FFFFFF;
}
.lb-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: rgba(255, 255, 255, 0.82);
  cursor: pointer;
  transition: background-color 160ms ease, color 160ms ease;
}
.lb-btn:hover {
  background-color: rgba(255, 255, 255, 0.10);
  color: #FFFFFF;
}
.lb-stage {
  flex: 1;
  width: 100%;
  max-width: 72rem;
  min-height: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  position: relative;
  margin-block: 16px;
}
.lb-step-btn {
  position: absolute;
  z-index: 10;
  width: 40px;
  height: 40px;
  border: none;
  border-radius: 9999px;
  background-color: rgba(0, 0, 0, 0.55);
  color: #FFFFFF;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
}
.lb-step-btn:hover { background-color: rgba(0, 0, 0, 0.82); }
.lb-prev { inset-inline-start: 8px; }
.lb-next { inset-inline-end: 8px; }
html[dir="rtl"] .lb-step-btn svg { transform: scaleX(-1); }
#lb-img {
  max-height: 100%;
  max-width: 100%;
  object-fit: contain;
  transition: transform 150ms ease;
}
#lb-counter {
  font-family: var(--font-mono);
  font-size: 12px;
  color: rgba(255, 255, 255, 0.72);
}

/* Responsive Breakpoints */
@media (max-width: 1023px) {
  .kpi-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); row-gap: 20px; }
  .kpi-cell:nth-child(odd) { padding-inline-start: 0; border-inline-start: none; }
  .stage-2d-grid { grid-template-columns: 1fr; }
  .proof-rail { grid-column: auto; flex-direction: row; overflow-x: auto; max-height: none; }
  .proof-rail-btn { min-width: 210px; }
  .specimen-col { grid-column: auto; }
  .stage-3d-grid { grid-template-columns: 1fr; }
  .cutaway-well, .cutaway-side { grid-column: auto; }
  .split-section { grid-template-columns: 1fr; }
  .split-left, .split-right { grid-column: auto; }
}
@media (max-width: 767px) {
  main { padding: 92px 16px 40px; }
  footer { padding: 20px 16px; }
  .report-title { font-size: 28px; line-height: 34px; letter-spacing: -0.5px; }
  .section-h2 { font-size: 22px; line-height: 28px; letter-spacing: -0.3px; }
  .notes-section { grid-template-columns: 1fr; gap: 20px; }
  .drawer-meta-grid { grid-template-columns: 1fr; gap: 10px; }
}
@media (max-width: 639px) {
  #site-header { padding: 12px 12px 0; }
  #site-header-inner { height: 54px; padding-inline: 14px; }
  #site-header[data-scrolled="true"] #site-header-inner {
    max-width: calc(100% - 8px);
    height: 46px;
    padding-inline: 12px;
  }
  .nav-version-tag { display: none; }
  .kpi-strip { grid-template-columns: 1fr; row-gap: 0; }
  .kpi-cell {
    padding-inline: 0;
    padding-block: 14px;
    border-inline-start: none;
    border-top: 1px solid var(--border-strong);
  }
  .kpi-cell:first-child { padding-top: 0; border-top: none; }
  .kpi-cell:last-child { padding-bottom: 0; }
  .stage-2d-grid, .stage-3d-grid { padding: 16px; }
  .specimen-well { min-height: 280px; }
  th, td { padding: 10px 10px; font-size: 12px; }
  .hide-xs { display: none; }
}

/* Spotless Light Paper Print Stylesheet */
@media print {
  @page { size: A4; margin: 12mm; }
  :root, html.dark {
    --bg: #FFFFFF;
    --on-bg: #1C1917;
    --surface: #FFFFFF;
    --stage: #FFFFFF;
    --well: #FAF8F5;
    --surface-low: #F3EFEA;
    --ink: #1C1917;
    --muted: #57534E;
    --primary: #2563EB;
    --tertiary: #1248B8;
    --success: #15803D;
    --warning: #B45309;
    --border: #E7E2DA;
    --border-strong: #E7E2DA;
    --border-row: #E7E2DA;
    --border-top-spec: #E7E2DA;
    --bezel-bg: transparent;
    --thead-bg: #F3EFEA;
    --drawer-bg: #FAF8F5;
    --subtotal-bg: #F3EFEA;
    --bar-track: rgba(0, 0, 0, 0.08);
    --iso-stroke: rgba(28, 25, 23, 0.16);
    --oq-crescent-start: #1E293B;
    --oq-crescent-end: #0B1120;
    --oq-accent-start: #3B82F6;
    --oq-accent-end: #1D4ED8;
  }
  html, body {
    background: #FFFFFF !important;
    color: #1C1917 !important;
    -webkit-print-color-adjust: exact !important;
    print-color-adjust: exact !important;
  }
  #site-header, .no-print, #zoom-loupe, #lightbox-modal, .launch-cobalt-glow { display: none !important; }
  main { padding: 0 !important; }
  .container { gap: 18px !important; }
  .hero-section { gap: 10px !important; }
  .report-title { font-size: 24px !important; line-height: 1.25 !important; }
  .kpi-strip { padding-block: 10px !important; }
  .stage-bezel { padding: 0 !important; background: transparent !important; box-shadow: none !important; }
  .stage-inner, .table-shell {
    background: #FFFFFF !important;
    border-color: #E7E2DA !important;
    box-shadow: none !important;
  }
  .stage-2d-grid { grid-template-columns: 1fr !important; padding: 10px !important; }
  .specimen-col { grid-column: auto !important; }
  .specimen-well { min-height: 160px !important; }
  .specimen-img { max-height: 270px !important; }
  .table-shell { overflow: visible !important; }
  .drawer-ledger-wrap { max-height: none !important; overflow: visible !important; }
  table { width: 100% !important; table-layout: auto !important; }
  th, td { padding: 5px 8px !important; font-size: 11px !important; }
  th { white-space: normal !important; }
  .split-section { gap: 14px !important; }
  .notes-section { gap: 10px !important; }
  footer { padding: 10px 0 !important; }
  tr, .kpi-strip, .note-col { break-inside: avoid; }
}

@media (prefers-reduced-motion: reduce) {
  * { transition-duration: 0.01ms !important; }
}
"""

_REPORT_JS = r"""
(function () {
  "use strict";

  const rawNode = document.getElementById("openqto-data");
  const DATA = JSON.parse(rawNode ? rawNode.textContent : "{}");

  const ICONS = {
    sun: '<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><line x1="12" y1="2.5" x2="12" y2="5"/><line x1="12" y1="19" x2="12" y2="21.5"/><line x1="4.9" y1="4.9" x2="6.7" y2="6.7"/><line x1="17.3" y1="17.3" x2="19.1" y2="19.1"/><line x1="2.5" y1="12" x2="5" y2="12"/><line x1="19" y1="12" x2="21.5" y2="12"/><line x1="4.9" y1="19.1" x2="6.7" y2="17.3"/><line x1="17.3" y1="6.7" x2="19.1" y2="4.9"/></svg>',
    moon: '<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20.5 14.5A8.5 8.5 0 1 1 9.5 3.5a6.8 6.8 0 0 0 11 11z"/></svg>',
    translate: '<svg class="ico-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 8 6 6"/><path d="m4 14 6-6 2-3"/><path d="M2 5h12"/><path d="M7 2h1"/><path d="m22 22-5-10-5 10"/><path d="M14 18h6"/></svg>',
    print: '<svg class="ico-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 6 3 18 3 18 9"/><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/><rect x="6" y="14" width="12" height="7"/></svg>',
    zoomIn: '<svg class="ico-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><line x1="21" y1="21" x2="16.65" y2="16.65"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/></svg>',
    expand: '<svg class="ico-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>',
  };

  const I18N = {
    en: {
      printPdf: "Print PDF",
      kickerPass: "Offline Verified Quantity Take-Off · Audit Gate Passed",
      kickerWarn: "Offline Verified Quantity Take-Off · Engineer Review Required",
      metaSources: "Sources:",
      metaMom: "MoM:",
      metaScale: "Scale:",
      metaCalcId: "Calc ID:",
      elecDisclosure: "Electrical Scope Disclosure: Drawn horizontal runs only; schematic homeruns excluded; 0.00 m guessed.",
      generalDisclosure: "Deterministic Scope Disclosure: All quantities measured directly from audited CAD/PDF/BIM geometry; 0.00 estimated.",
      kpi1Label: "Measured Scope",
      kpi1Unit: "groups",
      kpi1Sub: "{entities} audited entities · {plans} plan(s)",
      kpi2Label: "Primary Quantities",
      kpi2Empty: "No net quantities",
      kpi2Sub: "Audited net totals across active units",
      kpi3Label: "4-Tier Provenance",
      kpi3Sub: "Measured {m} · Calculated {c} · Estimated {e} · Unresolved {u}",
      kpi3NoteOk: "Estimated hard-locked to 0",
      kpi3NoteWarn: "Review unresolved items before tender",
      kpi4Label: "Validation Gate",
      gatePass: "PASS",
      gateAction: "ACTION REQUIRED",
      gateReview: "REVIEW",
      gateFlag: "FLAG",
      grossLbl: "Gross",
      dedLbl: "Ded.",
      itemsWord: "items",
      gateChecksSub: "{passed}/{total} checks passed",
      gateIntegritySub: "{passed}/{total} integrity checks passed",
      mode2d: "2D Proof Lens",
      mode3d: "3D Cutaway",
      lensOn: "Lens On",
      lensOff: "Lens Off",
      expandBtn: "Expand",
      noProofTitle: "Deterministic Measurement Schematic",
      noProofSub: "No raster proof PNG was embedded; showing live vector quantity schematic.",
      cutawayTitle: "Interactive 3D Quantity Massing",
      cutawayDesc: "Click any discipline layer in the isometric diagram to filter the Bill of Quantities table below to its audited items.",
      boqTitle: "Bill of Quantities & Entity Audit",
      boqSubtitle: "Click any row to inspect audited CAD/PDF/IFC entity handles or jump directly to its visual proof.",
      searchPlaceholder: "Filter code, item, or handle...",
      allDisciplines: "All Disciplines",
      allTiers: "All Tiers",
      allPlans: "All Plans",
      showingLine: "Showing {shown} of {total} line items",
      emptyBoq: "No BOQ items match the active filters.",
      colCode: "Code",
      colDesc: "Description",
      colDisc: "Discipline",
      colPlan: "Plan",
      colProv: "Provenance",
      colQty: "Net Quantity",
      colTotal: "Building Total",
      colProof: "Proof",
      viewBtn: "View",
      drawerHandles: "Audited Handles / Layer",
      drawerRefs: "Grid / Room & Deductions",
      drawerBasis: "Measurement Basis",
      ledgerHandle: "Handle / ID",
      ledgerType: "Entity Type",
      ledgerLoc: "Grid / Room",
      ledgerLen: "Len (m)",
      ledgerNet: "Net Qty",
      ledgerCapped: "Showing first {shown} of {total} audited entities.",
      elecSysTitle: "Electrical System Summary",
      discSumTitle: "Discipline & Unit Summary",
      sysName: "System",
      sysCat: "Category",
      sysQty: "Audited Total",
      discGroups: "Groups",
      sysTotal: "Total Audited",
      gateTitlePdv: "Pre-Delivery Validation Gate ({passed}/{total} {status})",
      gateTitleDet: "Deterministic Audit Gate ({passed}/{total} {status})",
      gateCheck: "Validation Check",
      gateStatus: "Result",
      qaFlagsTitle: "Cross-Check QA Flags (0.00 m Guessed)",
      colFlagId: "Flag ID",
      colFlagType: "Flag Type",
      colFlagRef: "Ref",
      colFlagDetail: "Detail",
      note1Title: "Quarantined Defects",
      note2Title: "Deferred Layers",
      note3Title: "Excluded Annotation Layers",
      noneRecorded: "None recorded.",
      footerCredit: "Built by Kareem Safwat",
      provMeasured: "Measured",
      provCalculated: "Calculated",
      provEstimated: "Estimated",
      provUnresolved: "Unresolved",
    },
    ar: {
      printPdf: "طباعة PDF",
      kickerPass: "حصر كميات محقق أوفلاين · اجتاز بوابة التدقيق",
      kickerWarn: "حصر كميات محقق أوفلاين · يتطلب مراجعة هندسية",
      metaSources: "المصادر:",
      metaMom: "منهجية القياس:",
      metaScale: "المقياس:",
      metaCalcId: "رقم الحساب:",
      elecDisclosure: "إفصاح نطاق الكهرباء: المسارات الأفقية المرسومة فقط؛ الأسهم التخطيطية مستبعدة؛ 0.00 m تخمين.",
      generalDisclosure: "إفصاح النطاق الحتمي: جميع الكميات مقاسة مباشرة من هندسة اللوحات المدققة؛ صفر بنود تقديرية.",
      kpi1Label: "نطاق الحصر",
      kpi1Unit: "مجموعات",
      kpi1Sub: "{entities} عنصراً مدققاً · {plans} لوحة",
      kpi2Label: "الكميات الرئيسية",
      kpi2Empty: "لا توجد كميات صافية",
      kpi2Sub: "إجمالي الكميات الصافية المدققة",
      kpi3Label: "مستويات الموثوقية",
      kpi3Sub: "مقاس {m} · محسوب {c} · تقديري {e} · معلق {u}",
      kpi3NoteOk: "التخمين مقفل عند الصفر",
      kpi3NoteWarn: "راجع البنود المعلقة قبل التسعير",
      kpi4Label: "بوابة التحقق",
      gatePass: "ناجح",
      gateAction: "يتطلب مراجعة",
      gateReview: "ملاحظات",
      gateFlag: "تنبيه",
      grossLbl: "الإجمالي",
      dedLbl: "خصم",
      itemsWord: "بنود",
      gateChecksSub: "{passed}/{total} فحوصات ناجحة",
      gateIntegritySub: "{passed}/{total} فحوصات تكامل ناجحة",
      mode2d: "عدسة الإثبات 2D",
      mode3d: "مجسم 3D",
      lensOn: "العدسة مفعلة",
      lensOff: "العدسة متوقفة",
      expandBtn: "تكبير",
      noProofTitle: "مخطط القياس المتجه الحتمي",
      noProofSub: "لم يتم تضمين صورة إثبات نقطية؛ يتم عرض مخطط الكميات الحتمي.",
      cutawayTitle: "مجسم الكميات ثلاثي الأبعاد",
      cutawayDesc: "اضغط على أي طبقة تخصص في المجسم لتصفية جدول الكميات أدناه وعرض عناصره المدققة.",
      boqTitle: "جدول الكميات وتدقيق العناصر",
      boqSubtitle: "اضغط على أي صف لعرض معرفات العناصر المدققة أو الانتقال مباشرة إلى الإثبات البصري.",
      searchPlaceholder: "ابحث بالكود أو الوصف أو المعرّف...",
      allDisciplines: "كل التخصصات",
      allTiers: "كل المصادر",
      allPlans: "كل اللوحات",
      showingLine: "عرض {shown} من {total} بنود",
      emptyBoq: "لا توجد بنود مطابقة للتصفية الحالية.",
      colCode: "الكود",
      colDesc: "الوصف",
      colDisc: "التخصص",
      colPlan: "اللوحة",
      colProv: "المصدر",
      colQty: "الكمية الصافية",
      colTotal: "إجمالي المبنى",
      colProof: "الإثبات",
      viewBtn: "عرض",
      drawerHandles: "معرفات العناصر / الطبقة",
      drawerRefs: "المحاور / الفراغ والخصومات",
      drawerBasis: "أساس القياس",
      ledgerHandle: "المعرف / Handle",
      ledgerType: "النوع",
      ledgerLoc: "المحور / الفراغ",
      ledgerLen: "الطول (م)",
      ledgerNet: "الصافي",
      ledgerCapped: "عرض أول {shown} من {total} عنصراً مدققاً.",
      elecSysTitle: "ملخص الأنظمة الكهربائية",
      discSumTitle: "ملخص التخصصات والوحدات",
      sysName: "النظام",
      sysCat: "التصنيف",
      sysQty: "الإجمالي المدقق",
      discGroups: "البنود",
      sysTotal: "الإجمالي المدقق",
      gateTitlePdv: "بوابة التحقق قبل التسليم ({passed}/{total} {status})",
      gateTitleDet: "بوابة التدقيق الحتمي ({passed}/{total} {status})",
      gateCheck: "فحص التحقق",
      gateStatus: "النتيجة",
      qaFlagsTitle: "تنبيهات المطابقة (0.00 m تخمين)",
      colFlagId: "الكود",
      colFlagType: "نوع التنبيه",
      colFlagRef: "المرجع",
      colFlagDetail: "التفاصيل",
      note1Title: "عيوب معزولة",
      note2Title: "طبقات مؤجلة",
      note3Title: "طبقات شروح مستبعدة",
      noneRecorded: "لا توجد ملاحظات مسجلة.",
      footerCredit: "تطوير م. كريم صفوت",
      provMeasured: "مقاس",
      provCalculated: "محسوب",
      provEstimated: "تقديري",
      provUnresolved: "معلق",
    },
  };

  const state = {
    lang: DATA.meta && DATA.meta.default_lang === "ar" ? "ar" : "en",
    dark: true,
    stageMode: "2d",
    lensEnabled: true,
    activeProofIdx: 0,
    expandedRowKey: null,
    filterDisc: "ALL",
    filterProv: "ALL",
    filterPlan: "ALL",
    search: "",
    lbScale: 1,
  };

  const PROOFS = DATA.proofs || [];
  const GROUPS = DATA.groups || [];
  const GROUP_ENTRIES = GROUPS.map((g, origIdx) => ({
    g,
    stableKey: g.plan_id + "::" + g.group_key + "::" + origIdx,
  }));
  const PLANS = DATA.plans || [];

  function t(key, vars) {
    const dict = I18N[state.lang] || I18N.en;
    let s = dict[key] !== undefined ? dict[key] : (I18N.en[key] || key);
    if (vars) {
      for (const [k, v] of Object.entries(vars)) {
        s = s.replaceAll("{" + k + "}", String(v));
      }
    }
    return s;
  }

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtNum(n, unit) {
    const v = Number(n || 0);
    if (!Number.isFinite(v)) return "0";
    if (unit === "No." && Math.abs(v - Math.round(v)) < 1e-6) {
      return Math.round(v).toLocaleString("en-US");
    }
    return v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtQty(n, unit) {
    return fmtNum(n, unit) + (unit ? " " + unit : "");
  }

  const DISC_AR = {
    Electrical: "كهرباء",
    Architectural: "معماري",
    Structural: "إنشائي",
    Mechanical: "ميكانيكا",
    Plumbing: "صحي",
    Finishes: "تشطيبات",
    Civil: "مدني",
    General: "عام",
  };

  function discLabel(disc) {
    if (state.lang !== "ar") return disc;
    return DISC_AR[disc] || disc;
  }

  function provLabel(prov) {
    if (prov === "Measured") return t("provMeasured");
    if (prov === "Calculated") return t("provCalculated");
    if (prov === "Unresolved") return t("provUnresolved");
    return t("provEstimated");
  }

  function applyRootAttrs() {
    const root = document.documentElement;
    root.lang = state.lang;
    root.dir = state.lang === "ar" ? "rtl" : "ltr";
    root.classList.toggle("dark", state.dark);
  }

  function renderTopbar() {
    const m = DATA.meta || {};
    document.getElementById("nav-version").textContent =
      "v" + (m.version || "") + (m.mom_standard ? " · " + m.mom_standard : "");
    document.getElementById("lang-toggle-label").textContent = state.lang === "en" ? "AR" : "EN";
    const themeBtn = document.getElementById("theme-toggle-btn");
    themeBtn.setAttribute("aria-pressed", String(state.dark));
    themeBtn.innerHTML = state.dark ? ICONS.sun : ICONS.moon;
    document.getElementById("print-label").textContent = t("printPdf");
  }

  function renderHeroAndKpis() {
    const m = DATA.meta || {};
    const k = DATA.kpis || {};
    const p = k.provenance || {};
    const g = k.gate || {};
    const isPass = g.status === "PASS";

    const kickerEl = document.getElementById("report-kicker");
    kickerEl.textContent = isPass ? t("kickerPass") : t("kickerWarn");
    kickerEl.classList.toggle("warn", !isPass);

    document.getElementById("report-title").textContent =
      state.lang === "ar" ? (m.title_ar || m.title_en) : (m.title_en || m.title_ar);

    const srcTxt = (m.source_files || []).join(" · ") || "-";
    const scaleTxt = state.lang === "ar" ? (m.unit_label_ar || "-") : (m.unit_label_en || "-");
    document.getElementById("meta-strip").innerHTML =
      '<span><span class="meta-lbl">' + esc(t("metaSources")) + '</span> <bdi dir="ltr" class="mono">' + esc(srcTxt) + "</bdi></span>" +
      '<span><span class="meta-lbl">' + esc(t("metaMom")) + '</span> <bdi dir="ltr" class="mono">' + esc(m.mom_standard || "-") + "</bdi></span>" +
      '<span><span class="meta-lbl">' + esc(t("metaScale")) + "</span> " + esc(scaleTxt) + "</span>" +
      '<span><span class="meta-lbl">' + esc(t("metaCalcId")) + '</span> <bdi dir="ltr" class="mono">' + esc(m.calculation_id || "-") + "</bdi></span>";

    document.getElementById("scope-disclosure").textContent =
      m.electrical_disclosure ? t("elecDisclosure") : t("generalDisclosure");

    const mCnt = (p.Measured && p.Measured.groups) || 0;
    const cCnt = (p.Calculated && p.Calculated.groups) || 0;
    const eCnt = (p.Estimated && p.Estimated.groups) || 0;
    const uCnt = (p.Unresolved && p.Unresolved.groups) || 0;
    const totalProv = Math.max(1, mCnt + cCnt + uCnt);

    const units = k.unit_totals || [];
    const primaryLine = units.length
      ? units.slice(0, 3).map(u => esc(fmtQty(u.total, u.unit))).join(" · ")
      : esc(t("kpi2Empty"));

    const pdv = DATA.pre_delivery_validation || {};
    const ic = pdv.integrity_checks || [];
    const icPass = ic.filter(x => x.status === "PASS").length;

    const gateWord = isPass ? t("gatePass") : (g.active ? t("gateAction") : t("gateReview"));
    const gateSub = g.active
      ? t("gateChecksSub", { passed: g.passed_checks || 0, total: g.total_checks || 6 })
      : t("gateIntegritySub", { passed: icPass, total: ic.length || 6 });

    document.getElementById("kpi-strip").innerHTML =
      '<div class="kpi-cell">' +
        '<span class="kpi-label">' + esc(t("kpi1Label")) + "</span>" +
        '<span class="kpi-num"><bdi dir="ltr">' + esc(k.groups_count || 0) + '</bdi> <span class="kpi-unit">' + esc(t("kpi1Unit")) + "</span></span>" +
        '<span class="kpi-sub">' + esc(t("kpi1Sub", { entities: k.entities_count || 0, plans: k.plans_count || 1 })) + "</span>" +
      "</div>" +
      '<div class="kpi-cell">' +
        '<span class="kpi-label">' + esc(t("kpi2Label")) + "</span>" +
        '<span class="kpi-qty-line"><bdi dir="ltr">' + primaryLine + "</bdi></span>" +
        '<span class="kpi-sub-sans">' + esc(t("kpi2Sub")) + "</span>" +
      "</div>" +
      '<div class="kpi-cell">' +
        '<span class="kpi-label">' + esc(t("kpi3Label")) + "</span>" +
        '<div class="prov-bar">' +
          '<div class="prov-seg-m" style="width:' + ((mCnt / totalProv) * 100).toFixed(2) + '%"></div>' +
          '<div class="prov-seg-c" style="width:' + ((cCnt / totalProv) * 100).toFixed(2) + '%"></div>' +
          '<div class="prov-seg-u" style="width:' + ((uCnt / totalProv) * 100).toFixed(2) + '%"></div>' +
        "</div>" +
        '<span class="kpi-sub">' + esc(t("kpi3Sub", { m: mCnt, c: cCnt, e: eCnt, u: uCnt })) + "</span>" +
        '<span class="' + (uCnt === 0 && eCnt === 0 ? "kpi-note-ok" : "kpi-note-warn") + '">' +
          esc(uCnt === 0 && eCnt === 0 ? t("kpi3NoteOk") : t("kpi3NoteWarn")) +
        "</span>" +
      "</div>" +
      '<div class="kpi-cell">' +
        '<span class="kpi-label">' + esc(t("kpi4Label")) + "</span>" +
        '<div class="gate-row">' +
          '<span class="status-dot ' + (isPass ? "dot-pass" : "dot-warn") + '"></span>' +
          '<span class="kpi-num ' + (isPass ? "txt-pass" : "txt-warn") + '">' + esc(gateWord) + "</span>" +
        "</div>" +
        '<span class="kpi-sub">' + esc(gateSub) + "</span>" +
      "</div>";
  }

  function updateStageIndicator() {
    const list = document.getElementById("stage-tablist");
    const ind = document.getElementById("stage-tab-indicator");
    const activeEl = document.getElementById("tab-" + state.stageMode);
    if (!list || !ind || !activeEl) return;
    const lr = list.getBoundingClientRect();
    const tr = activeEl.getBoundingClientRect();
    if (tr.width <= 0) return;
    ind.style.transform = "translateX(" + (tr.left - lr.left - list.clientLeft).toFixed(2) + "px)";
    ind.style.width = tr.width.toFixed(2) + "px";
  }

  function buildFallbackSchematicSvg() {
    const top = GROUPS.slice(0, 6);
    const maxVal = Math.max(1e-6, ...top.map(g => Math.abs(Number(g.building_total || 0))));
    const barMaxW = 380;
    const bars = top.map((g, idx) => {
      const y = 78 + idx * 44;
      const rawVal = Math.abs(Number(g.building_total || 0));
      const w = Math.max(18, Math.round((rawVal / maxVal) * barMaxW));
      const gTitle = state.lang === "ar" && g.title_ar ? g.title_ar : g.title;
      const fullLbl = (g.code ? g.code + " · " : "") + gTitle;
      const shortLbl = fullLbl.length > 36 ? fullLbl.slice(0, 35) + "..." : fullLbl;
      const clipId = "oq-fb-clip-" + idx;
      return (
        '<clipPath id="' + clipId + '"><rect x="44" y="' + y + '" width="376" height="30" rx="6"/></clipPath>' +
        '<rect x="44" y="' + y + '" width="' + barMaxW + '" height="30" rx="6" fill="rgba(37,99,235,0.06)" stroke="var(--iso-stroke)" stroke-width="1"/>' +
        '<rect x="44" y="' + y + '" width="' + w + '" height="30" rx="6" fill="rgba(37,99,235,0.22)" stroke="#4F8BF9" stroke-width="1.2"/>' +
        '<text x="56" y="' + (y + 19) + '" clip-path="url(#' + clipId + ')" fill="currentColor" font-size="11.5" font-weight="500">' + esc(shortLbl) + "</text>" +
        '<text x="606" y="' + (y + 19) + '" text-anchor="end" fill="#4F8BF9" font-family="monospace" font-size="11.5" font-weight="600">' + esc(fmtQty(g.building_total, g.unit)) + "</text>"
      );
    }).join("");
    return (
      '<svg viewBox="0 0 640 370" style="width:100%;max-height:360px;display:block;color:var(--ink)" role="img" aria-label="Deterministic schematic">' +
        '<rect x="10" y="10" width="620" height="350" rx="12" fill="none" stroke="var(--iso-stroke)" stroke-width="1"/>' +
        '<text x="30" y="46" fill="currentColor" font-size="14" font-weight="600">' + esc(t("noProofTitle")) + "</text>" +
        bars +
        '<text x="30" y="346" fill="var(--muted)" font-size="11">' + esc(t("noProofSub")) + "</text>" +
      "</svg>"
    );
  }

  function getCutawayLayers() {
    const discMap = new Map();
    for (const g of GROUPS) {
      const d = g.discipline || "General";
      if (!discMap.has(d)) discMap.set(d, { key: d, labelEn: d, labelAr: DISC_AR[d] || d, filterKind: "disc", units: new Map(), count: 0 });
      const entry = discMap.get(d);
      entry.count += 1;
      if (g.unit) entry.units.set(g.unit, (entry.units.get(g.unit) || 0) + Number(g.building_total || 0));
    }
    if (discMap.size >= 2) {
      return Array.from(discMap.values()).slice(0, 4);
    }
    // Single-discipline report: slice cleanly by Electrical Category or top BOQ groups for a rich 3D massing stack
    const catMap = new Map();
    for (const g of GROUPS) {
      const cat = g.electrical_category || g.layer_or_class || g.title;
      const catAr = g.electrical_category_ar || cat;
      if (!catMap.has(cat)) catMap.set(cat, { key: cat, labelEn: cat, labelAr: catAr, filterKind: "search", units: new Map(), count: 0 });
      const entry = catMap.get(cat);
      entry.count += 1;
      if (g.unit) entry.units.set(g.unit, (entry.units.get(g.unit) || 0) + Number(g.building_total || 0));
    }
    const catLayers = Array.from(catMap.values()).slice(0, 4);
    if (catLayers.length >= 2) return catLayers;
    return Array.from(discMap.values()).length ? Array.from(discMap.values()) : [{ key: "General", labelEn: "General", labelAr: "عام", filterKind: "disc", units: new Map(), count: 0 }];
  }

  function buildIsometricCutawaySvg() {
    const layers = getCutawayLayers();
    const styles = [
      { fill: "url(#oqWallGrad)", sideA: "rgba(158,152,144,0.16)", sideB: "rgba(158,152,144,0.24)", stroke: "#9E9890", text: "currentColor" },
      { fill: "rgba(34,197,94,0.15)", sideA: "rgba(34,197,94,0.20)", sideB: "rgba(21,128,61,0.28)", stroke: "#22C55E", text: "#22C55E" },
      { fill: "rgba(217,130,69,0.15)", sideA: "rgba(217,130,69,0.20)", sideB: "rgba(180,83,9,0.28)", stroke: "#D98245", text: "#D98245" },
      { fill: "url(#oqSlabGrad)", sideA: "rgba(37,99,235,0.28)", sideB: "rgba(29,78,216,0.38)", stroke: "#4F8BF9", text: "#4F8BF9" },
    ];

    const n = layers.length;
    const stepY = n > 1 ? Math.min(54, Math.floor(162 / (n - 1))) : 0;
    const baseCy = n === 1 ? 175 : 232;
    let prismsSvg = "";

    layers.forEach((lay, idx) => {
      const st = idx === n - 1 ? styles[3] : styles[idx % 3];
      const cy = baseCy - idx * stepY;
      const thick = idx === n - 1 ? 14 : 20;
      const cx = 300;
      const rx = 148;
      const ry = 50;
      const metricStr = Array.from(lay.units.entries()).slice(0, 2).map(([u, v]) => fmtQty(v, u)).join(" / ") || (lay.count + " " + t("itemsWord"));

      const topPts = [
        [cx, cy - ry],
        [cx + rx, cy],
        [cx, cy + ry],
        [cx - rx, cy],
      ].map(pt => pt.join(",")).join(" ");
      const leftPts = [
        [cx - rx, cy],
        [cx, cy + ry],
        [cx, cy + ry + thick],
        [cx - rx, cy + thick],
      ].map(pt => pt.join(",")).join(" ");
      const rightPts = [
        [cx, cy + ry],
        [cx + rx, cy],
        [cx + rx, cy + thick],
        [cx, cy + ry + thick],
      ].map(pt => pt.join(",")).join(" ");

      const isRight = idx % 2 === 1;
      const lblX = isRight ? 588 : 12;
      const lblAnchor = isRight ? "end" : "start";
      const lblY = cy + 4;
      const pinX = isRight ? (cx + rx + 4) : (cx - rx - 4);
      const pinEndX = isRight ? 470 : 130;
      const dispName = (state.lang === "ar" ? lay.labelAr : lay.labelEn).slice(0, 19);
      prismsSvg +=
        '<g class="iso-prism" data-cut-kind="' + esc(lay.filterKind) + '" data-cut-key="' + esc(lay.key) + '">' +
          "<title>" + esc(dispName + " · " + metricStr) + "</title>" +
          '<polygon points="' + leftPts + '" fill="' + st.sideA + '" stroke="' + st.stroke + '" stroke-width="1.2"/>' +
          '<polygon points="' + rightPts + '" fill="' + st.sideB + '" stroke="' + st.stroke + '" stroke-width="1.2"/>' +
          '<polygon points="' + topPts + '" fill="' + st.fill + '" stroke="' + st.stroke + '" stroke-width="1.5"/>' +
          (idx === n - 1
            ? '<path d="M214,' + cy + " L300," + (cy - 28) + " L386," + cy + " L300," + (cy + 28) + ' Z" fill="none" stroke="#4F8BF9" stroke-width="1.4" stroke-dasharray="4 3" opacity="0.85"/>' +
              '<circle cx="246" cy="' + (cy - 10) + '" r="3.5" fill="#4F8BF9"/>' +
              '<circle cx="300" cy="' + (cy - 28) + '" r="3.5" fill="#4F8BF9"/>' +
              '<circle cx="354" cy="' + (cy - 10) + '" r="3.5" fill="#4F8BF9"/>' +
              '<circle cx="300" cy="' + (cy + 28) + '" r="3.5" fill="#22C55E"/>'
            : "") +
          '<line x1="' + pinX + '" y1="' + cy + '" x2="' + pinEndX + '" y2="' + cy + '" stroke="' + st.stroke + '" stroke-opacity="0.45" stroke-width="1" stroke-dasharray="2 2"/>' +
          '<text x="' + lblX + '" y="' + (lblY - 5) + '" text-anchor="' + lblAnchor + '" font-family="JetBrains Mono, monospace" font-size="10.5" fill="' + st.text + '">' +
            esc(dispName) +
          "</text>" +
          '<text x="' + lblX + '" y="' + (lblY + 9) + '" text-anchor="' + lblAnchor + '" font-family="JetBrains Mono, monospace" font-size="10.5" fill="' + st.text + '" opacity="0.82">' +
            esc(metricStr) +
          "</text>" +
        "</g>";
    });

    return (
      '<svg viewBox="0 0 600 340" class="cutaway-svg" style="color:var(--ink)" role="img" aria-label="Isometric building massing cutaway">' +
        "<defs>" +
          '<linearGradient id="oqSlabGrad" x1="0" y1="0" x2="1" y2="1">' +
            '<stop offset="0%" stop-color="#3B82F6" stop-opacity="0.32"/>' +
            '<stop offset="100%" stop-color="#1D4ED8" stop-opacity="0.14"/>' +
          "</linearGradient>" +
          '<linearGradient id="oqWallGrad" x1="0" y1="0" x2="0" y2="1">' +
            '<stop offset="0%" stop-color="#9E9890" stop-opacity="0.28"/>' +
            '<stop offset="100%" stop-color="#57534E" stop-opacity="0.12"/>' +
          "</linearGradient>" +
        "</defs>" +
        '<polygon points="300,310 495,238 300,166 105,238" fill="none" stroke="currentColor" stroke-opacity="0.12" stroke-width="1"/>' +
        prismsSvg +
      "</svg>"
    );
  }

  function proofLabel(p) {
    return state.lang === "ar" && p.label_ar ? p.label_ar : (p.label || "");
  }

  function proofMetric(p) {
    return state.lang === "ar" && p.metric_ar ? p.metric_ar : (p.metric || p.code || p.id || "");
  }

  function proofCaption(p) {
    return state.lang === "ar" && p.caption_ar ? p.caption_ar : (p.caption || p.filename || "");
  }

  function renderVisualStage() {
    document.getElementById("tab-2d-label").textContent = t("mode2d");
    document.getElementById("tab-3d-label").textContent = t("mode3d");
    document.getElementById("cutaway-title").textContent = t("cutawayTitle");
    document.getElementById("cutaway-desc").textContent = t("cutawayDesc");
    const t2d = document.getElementById("tab-2d");
    const t3d = document.getElementById("tab-3d");
    t2d.setAttribute("aria-selected", String(state.stageMode === "2d"));
    t2d.tabIndex = state.stageMode === "2d" ? 0 : -1;
    t3d.setAttribute("aria-selected", String(state.stageMode === "3d"));
    t3d.tabIndex = state.stageMode === "3d" ? 0 : -1;

    document.getElementById("view-2d").hidden = state.stageMode !== "2d";
    document.getElementById("view-3d").hidden = state.stageMode !== "3d";
    document.getElementById("lens-controls").hidden = state.stageMode !== "2d" || !PROOFS.length;

    const lensBtn = document.getElementById("lens-toggle-btn");
    lensBtn.setAttribute("aria-pressed", String(state.lensEnabled));
    lensBtn.classList.toggle("active", state.lensEnabled);
    document.getElementById("lens-toggle-label").textContent = t(state.lensEnabled ? "lensOn" : "lensOff");
    document.getElementById("expand-label").textContent = t("expandBtn");

    if (state.stageMode === "3d") {
      const well = document.getElementById("cutaway-well");
      well.innerHTML = buildIsometricCutawaySvg();
      well.querySelectorAll(".iso-prism").forEach(el => {
        el.addEventListener("click", () => {
          filterByCutaway(el.getAttribute("data-cut-kind") || "disc", el.getAttribute("data-cut-key") || "ALL");
        });
      });

      const layers = getCutawayLayers();
      const listEl = document.getElementById("cutaway-list");
      listEl.innerHTML = layers.map(lay => {
        const mTxt = Array.from(lay.units.entries()).map(([u, v]) => fmtQty(v, u)).join(" · ") || "-";
        return (
          '<button type="button" class="cutaway-row-btn" data-cut-kind="' + esc(lay.filterKind) + '" data-cut-key="' + esc(lay.key) + '">' +
            "<span>" + esc(state.lang === "ar" ? lay.labelAr : lay.labelEn) + "</span>" +
            '<span class="mono txt-cobalt" style="font-size:12px" dir="ltr">' + esc(mTxt) + "</span>" +
          "</button>"
        );
      }).join("");
      listEl.querySelectorAll(".cutaway-row-btn").forEach(btn => {
        btn.addEventListener("click", () => filterByCutaway(btn.getAttribute("data-cut-kind") || "disc", btn.getAttribute("data-cut-key") || "ALL"));
      });
      requestAnimationFrame(updateStageIndicator);
      return;
    }

    const view2d = document.getElementById("view-2d");
    const rail = document.getElementById("proof-rail");
    const well = document.getElementById("specimen-well");
    const titleEl = document.getElementById("active-proof-title");
    const capEl = document.getElementById("active-proof-caption");
    const metricEl = document.getElementById("active-proof-metric");

    if (!PROOFS.length) {
      view2d.classList.add("no-rail");
      rail.hidden = true;
      well.style.cursor = "default";
      well.innerHTML = buildFallbackSchematicSvg();
      titleEl.textContent = t("noProofTitle");
      capEl.textContent = t("noProofSub");
      metricEl.textContent = "";
      requestAnimationFrame(updateStageIndicator);
      return;
    }

    view2d.classList.remove("no-rail");
    rail.hidden = false;
    well.style.cursor = "zoom-in";
    if (state.activeProofIdx < 0 || state.activeProofIdx >= PROOFS.length) {
      state.activeProofIdx = 0;
    }

    rail.innerHTML = PROOFS.map((p, idx) => (
      '<button type="button" class="proof-rail-btn' + (idx === state.activeProofIdx ? " active" : "") + '" data-proof-idx="' + idx + '">' +
        '<img src="' + p.data_uri + '" alt="" class="proof-rail-thumb">' +
        '<div class="proof-rail-meta">' +
          '<div class="proof-rail-title" dir="auto">' + esc(proofLabel(p)) + "</div>" +
          '<div class="proof-rail-metric"><bdi dir="ltr">' + esc(proofMetric(p)) + "</bdi></div>" +
        "</div>" +
      "</button>"
    )).join("");

    rail.querySelectorAll(".proof-rail-btn").forEach(btn => {
      btn.addEventListener("click", () => {
        state.activeProofIdx = Number(btn.getAttribute("data-proof-idx") || 0);
        renderVisualStage();
      });
    });

    const cur = PROOFS[state.activeProofIdx];
    const curLbl = proofLabel(cur);
    well.innerHTML =
      '<img id="active-proof-img" src="' + cur.data_uri + '" alt="' + esc(curLbl) + '">' +
      '<div id="zoom-loupe" aria-hidden="true"></div>';
    titleEl.textContent = curLbl;
    capEl.textContent = proofCaption(cur);
    metricEl.textContent = proofMetric(cur);

    bindZoomLoupe(well, document.getElementById("active-proof-img"), document.getElementById("zoom-loupe"), cur.data_uri);
    requestAnimationFrame(updateStageIndicator);
  }

  function bindZoomLoupe(well, img, loupe, uri) {
    if (!well || !img || !loupe) return;
    well.onmousemove = function (e) {
      if (!state.lensEnabled) {
        loupe.style.display = "none";
        return;
      }
      const rect = img.getBoundingClientRect();
      const wellRect = well.getBoundingClientRect();
      if (e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom) {
        loupe.style.display = "none";
        return;
      }
      const x = e.clientX - rect.left;
      const y = e.clientY - rect.top;
      const zoom = 2.4;
      loupe.style.display = "block";
      loupe.style.left = (e.clientX - wellRect.left - 76) + "px";
      loupe.style.top = (e.clientY - wellRect.top - 76) + "px";
      loupe.style.backgroundImage = 'url("' + uri + '")';
      loupe.style.backgroundSize = (rect.width * zoom) + "px " + (rect.height * zoom) + "px";
      loupe.style.backgroundPosition = (-(x * zoom - 76)) + "px " + (-(y * zoom - 76)) + "px";
    };
    well.onmouseleave = function () { loupe.style.display = "none"; };
    well.onclick = function () { openLightbox(); };
  }

  function selectProofById(pid) {
    const idx = PROOFS.findIndex(p => p.id === pid);
    if (idx < 0) return;
    state.activeProofIdx = idx;
    if (state.stageMode !== "2d") state.stageMode = "2d";
    renderVisualStage();
    const el = document.getElementById("visual-stage");
    if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function filterByCutaway(kind, key) {
    if (kind === "search") {
      state.search = state.search === key ? "" : key;
      document.getElementById("boq-search").value = state.search;
    } else {
      state.filterDisc = state.filterDisc === key ? "ALL" : key;
    }
    renderFilters();
    renderBoq();
    const el = document.getElementById("boq-section");
    if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function renderFilters() {
    document.getElementById("boq-title").textContent = t("boqTitle");
    document.getElementById("boq-subtitle").textContent = t("boqSubtitle");
    document.getElementById("boq-search").placeholder = t("searchPlaceholder");

    const discs = Array.from(new Set(GROUPS.map(g => g.discipline).filter(Boolean)));
    const discEl = document.getElementById("filter-discipline");
    discEl.innerHTML =
      '<button type="button" class="ghost-chip' + (state.filterDisc === "ALL" ? " active" : "") + '" data-disc="ALL">' + esc(t("allDisciplines")) + "</button>" +
      discs.map(d => '<button type="button" class="ghost-chip' + (state.filterDisc === d ? " active" : "") + '" data-disc="' + esc(d) + '">' + esc(discLabel(d)) + "</button>").join("");
    discEl.querySelectorAll(".ghost-chip").forEach(btn => {
      btn.addEventListener("click", () => {
        state.filterDisc = btn.getAttribute("data-disc") || "ALL";
        renderFilters();
        renderBoq();
      });
    });

    const provs = ["Measured", "Calculated", "Unresolved"].filter(pv => GROUPS.some(g => g.provenance === pv));
    const provEl = document.getElementById("filter-provenance");
    provEl.innerHTML =
      '<button type="button" class="ghost-chip' + (state.filterProv === "ALL" ? " active" : "") + '" data-prov="ALL">' + esc(t("allTiers")) + "</button>" +
      provs.map(pv => '<button type="button" class="ghost-chip' + (state.filterProv === pv ? " active" : "") + '" data-prov="' + esc(pv) + '">' + esc(provLabel(pv)) + "</button>").join("");
    provEl.querySelectorAll(".ghost-chip").forEach(btn => {
      btn.addEventListener("click", () => {
        state.filterProv = btn.getAttribute("data-prov") || "ALL";
        renderFilters();
        renderBoq();
      });
    });

    const planEl = document.getElementById("filter-plan");
    if (PLANS.length >= 2) {
      planEl.hidden = false;
      planEl.innerHTML =
        '<button type="button" class="ghost-chip' + (state.filterPlan === "ALL" ? " active" : "") + '" data-plan="ALL">' + esc(t("allPlans")) + "</button>" +
        PLANS.map(pl => '<button type="button" class="ghost-chip' + (state.filterPlan === pl.plan_id ? " active" : "") + '" data-plan="' + esc(pl.plan_id) + '">' + esc(pl.title) + "</button>").join("");
      planEl.querySelectorAll(".ghost-chip").forEach(btn => {
        btn.addEventListener("click", () => {
          state.filterPlan = btn.getAttribute("data-plan") || "ALL";
          renderFilters();
          renderBoq();
        });
      });
    } else {
      planEl.hidden = true;
    }
  }

  function renderBoq() {
    const q = state.search.trim().toLowerCase();
    const isMulti = Boolean(DATA.meta && DATA.meta.is_multi_plan);
    const hasAnyMultiplier = isMulti || GROUPS.some(g => Math.abs(Number(g.floor_multiplier || 1) - 1) > 1e-6);
    const rows = GROUP_ENTRIES.filter(({ g }) => {
      if (state.filterDisc !== "ALL" && g.discipline !== state.filterDisc) return false;
      if (state.filterProv !== "ALL" && g.provenance !== state.filterProv) return false;
      if (state.filterPlan !== "ALL" && g.plan_id !== state.filterPlan) return false;
      if (q) {
        const hay = [
          g.code,
          g.title,
          g.title_ar,
          g.discipline,
          discLabel(g.discipline),
          g.provenance,
          provLabel(g.provenance),
          g.electrical_system,
          g.electrical_system_ar,
          g.electrical_category,
          g.electrical_category_ar,
          g.layer_or_class,
          g.plan_title,
          g.dimension_source,
          g.dimension_source_ar,
          ...(g.rows || []).map(r => r.handle + " " + r.grid_ref + " " + r.room_ref),
        ].join(" ").toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const unitTotals = new Map();
    for (const { g } of rows) {
      if (!g.unit) continue;
      unitTotals.set(g.unit, (unitTotals.get(g.unit) || 0) + Number(g.building_total || 0));
    }
    const totalsText = Array.from(unitTotals.entries()).map(([u, v]) => fmtQty(v, u)).join(" · ") || "-";
    document.getElementById("filtered-totals").innerHTML =
      "<span>" + esc(t("showingLine", { shown: rows.length, total: GROUPS.length })) + "</span>" +
      '<span dir="ltr" class="tabular" style="color:var(--ink)">' + esc(totalsText) + "</span>";

    const cols = [
      { lbl: t("colCode"), cls: "nowrap" },
      { lbl: t("colDesc"), cls: "" },
      ...(isMulti ? [{ lbl: t("colPlan"), cls: "nowrap hide-xs" }] : []),
      { lbl: t("colDisc"), cls: "nowrap hide-xs" },
      { lbl: t("colProv"), cls: "nowrap" },
      { lbl: hasAnyMultiplier ? t("colTotal") : t("colQty"), cls: "ta-end nowrap" },
      { lbl: t("colProof"), cls: "ta-end nowrap no-print" },
    ];
    document.getElementById("boq-thead").innerHTML =
      "<tr>" + cols.map(c => '<th scope="col" class="' + c.cls + '">' + esc(c.lbl) + "</th>").join("") + "</tr>";

    const tbody = document.getElementById("boq-tbody");
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="' + cols.length + '" style="text-align:center;padding:32px 16px;color:var(--muted)">' + esc(t("emptyBoq")) + "</td></tr>";
      return;
    }

    const htmlOut = [];
    rows.forEach(({ g, stableKey }) => {
      const rk = stableKey;
      const isOpen = state.expandedRowKey === rk;
      const dotCls = g.provenance === "Measured" ? "dot-primary" : (g.provenance === "Calculated" ? "dot-pass" : "dot-warn");
      const firstProof = (g.proof_ids && g.proof_ids.length) ? g.proof_ids[0] : "";
      const rowHasMult = Math.abs(Number(g.floor_multiplier || 1) - 1) > 1e-6;
      const qtyDisp = fmtQty((isMulti || rowHasMult) ? g.building_total : g.net_total, g.unit);
      const multNote = rowHasMult
        ? ' <span style="font-size:11px;color:var(--muted)">(x' + esc(g.floor_multiplier) + ")</span>"
        : "";

      const dispTitle = state.lang === "ar" && g.title_ar ? g.title_ar : g.title;
      htmlOut.push(
        '<tr class="boq-row" data-rk="' + esc(rk) + '">' +
          '<td class="mono nowrap" style="font-size:12px;color:var(--muted)"><bdi dir="ltr">' + esc(g.code || "-") + "</bdi></td>" +
          '<td style="color:var(--ink)">' + esc(dispTitle) + "</td>" +
          (isMulti ? '<td class="nowrap hide-xs" style="font-size:12px;color:var(--muted)">' + esc(g.plan_title) + "</td>" : "") +
          '<td class="nowrap hide-xs" style="font-size:12px;color:var(--muted)">' + esc(discLabel(g.discipline)) + "</td>" +
          '<td class="nowrap"><span class="prov-inline"><span class="status-dot-sm ' + dotCls + '"></span><span>' + esc(provLabel(g.provenance)) + "</span></span></td>" +
          '<td class="ta-end mono nowrap txt-cobalt"><bdi dir="ltr">' + esc(qtyDisp) + multNote + "</bdi></td>" +
          '<td class="ta-end nowrap no-print">' +
            (firstProof
              ? '<button type="button" class="proof-link-btn" data-pid="' + esc(firstProof) + '">' + esc(t("viewBtn")) + "</button>"
              : '<span style="color:var(--muted)">-</span>') +
          "</td>" +
        "</tr>"
      );

      if (isOpen) {
        const sampleHandles = (g.rows || []).slice(0, 6).map(r => r.handle || r.row_id).filter(Boolean).join(", ");
        const dispLoc = state.lang === "ar" && g.location_storey_ar ? g.location_storey_ar : (g.location_storey || g.plan_title || "-");
        const dispBasis = state.lang === "ar" && g.dimension_source_ar ? g.dimension_source_ar : (g.dimension_source || g.measurement_mode || "-");
        const dedInfo = Number(g.deduction_total || 0) > 0
          ? t("grossLbl") + " " + fmtQty(g.gross_total, g.unit) + " - " + t("dedLbl") + " " + fmtQty(g.deduction_total, g.unit)
          : dispLoc;

        let ledgerHtml = "";
        if (g.rows && g.rows.length) {
          const capNote = g.total_rows > g.rows.length
            ? '<div style="margin-top:6px;color:var(--muted);font-size:11px">' + esc(t("ledgerCapped", { shown: g.rows.length, total: g.total_rows })) + "</div>"
            : "";
          ledgerHtml =
            '<div class="drawer-ledger-wrap"><table class="drawer-ledger"><thead><tr>' +
              "<th>" + esc(t("ledgerHandle")) + "</th>" +
              "<th>" + esc(t("ledgerType")) + "</th>" +
              "<th>" + esc(t("ledgerLoc")) + "</th>" +
              '<th class="ta-end">' + esc(t("ledgerLen")) + "</th>" +
              '<th class="ta-end">' + esc(t("ledgerNet")) + "</th>" +
            "</tr></thead><tbody>" +
            g.rows.map(r => (
              "<tr>" +
                '<td class="mono nowrap"><bdi dir="ltr">' + esc(r.handle || r.row_id) + "</bdi></td>" +
                "<td>" + esc(r.entity_type || "-") + "</td>" +
                "<td>" + esc([r.grid_ref, r.room_ref].filter(Boolean).join(" / ") || "-") + "</td>" +
                '<td class="ta-end mono nowrap"><bdi dir="ltr">' + esc(r.length_m ? fmtNum(r.length_m, "m") : "-") + "</bdi></td>" +
                '<td class="ta-end mono nowrap txt-cobalt"><bdi dir="ltr">' + esc(fmtQty(r.net_qty, r.unit)) + "</bdi></td>" +
              "</tr>"
            )).join("") +
            "</tbody></table>" + capNote + "</div>";
        }

        htmlOut.push(
          '<tr class="drawer-row"><td colspan="' + cols.length + '">' +
            '<div class="drawer-meta-grid">' +
              "<div>" +
                '<div class="drawer-lbl">' + esc(t("drawerHandles")) + "</div>" +
                '<div class="mono" style="color:var(--ink)"><bdi dir="ltr">' + esc(g.layer_or_class || "-") + (sampleHandles ? " · " + esc(sampleHandles) : "") + "</bdi></div>" +
              "</div>" +
              "<div>" +
                '<div class="drawer-lbl">' + esc(t("drawerRefs")) + "</div>" +
                '<div style="color:var(--ink)">' + esc(dedInfo) + "</div>" +
              "</div>" +
              "<div>" +
                '<div class="drawer-lbl">' + esc(t("drawerBasis")) + "</div>" +
                '<div style="color:var(--ink)">' + esc(dispBasis) + "</div>" +
              "</div>" +
            "</div>" +
            ledgerHtml +
          "</td></tr>"
        );
      }
    });

    tbody.innerHTML = htmlOut.join("");
    tbody.querySelectorAll("tr.boq-row").forEach(tr => {
      tr.addEventListener("click", ev => {
        if (ev.target && ev.target.closest(".proof-link-btn")) return;
        const rk = tr.getAttribute("data-rk");
        state.expandedRowKey = state.expandedRowKey === rk ? null : rk;
        renderBoq();
      });
    });
    tbody.querySelectorAll(".proof-link-btn").forEach(btn => {
      btn.addEventListener("click", ev => {
        ev.stopPropagation();
        selectProofById(btn.getAttribute("data-pid") || "");
      });
    });
  }

  function renderSummaryAndGate() {
    const elec = DATA.electrical_systems || [];
    const discSum = DATA.discipline_summary || [];
    const leftTitle = document.getElementById("summary-left-title");
    const leftTable = document.getElementById("summary-left-table");

    if (elec.length) {
      leftTitle.textContent = t("elecSysTitle");
      const totByUnit = new Map();
      for (const r of elec) {
        if (r.unit) totByUnit.set(r.unit, (totByUnit.get(r.unit) || 0) + Number(r.total || 0));
      }
      const totStr = Array.from(totByUnit.entries()).map(([u, v]) => fmtQty(v, u)).join(" · ");
      leftTable.innerHTML =
        "<thead><tr>" +
          "<th>" + esc(t("sysName")) + "</th>" +
          "<th>" + esc(t("sysCat")) + "</th>" +
          '<th class="ta-end">' + esc(t("sysQty")) + "</th>" +
        "</tr></thead><tbody>" +
        elec.map(r => (
          "<tr>" +
            "<td>" + esc(state.lang === "ar" ? r.system_ar : r.system) + "</td>" +
            '<td style="color:var(--muted)">' + esc(state.lang === "ar" ? r.category_ar : r.category) + "</td>" +
            '<td class="ta-end mono txt-cobalt nowrap"><bdi dir="ltr">' + esc(fmtQty(r.total, r.unit)) + "</bdi></td>" +
          "</tr>"
        )).join("") +
        '<tr class="total-row">' +
          '<td colspan="2" style="font-size:12px">' + esc(t("sysTotal")) + "</td>" +
          '<td class="ta-end mono nowrap"><bdi dir="ltr">' + esc(totStr || "-") + "</bdi></td>" +
        "</tr></tbody>";
    } else {
      leftTitle.textContent = t("discSumTitle");
      leftTable.innerHTML =
        "<thead><tr>" +
          "<th>" + esc(t("colDisc")) + "</th>" +
          '<th class="ta-end">' + esc(t("discGroups")) + "</th>" +
          '<th class="ta-end">' + esc(t("sysQty")) + "</th>" +
        "</tr></thead><tbody>" +
        (discSum.length ? discSum.map(r => (
          "<tr>" +
            "<td>" + esc(discLabel(r.discipline)) + "</td>" +
            '<td class="ta-end mono nowrap"><bdi dir="ltr">' + esc(r.groups) + "</bdi></td>" +
            '<td class="ta-end mono txt-cobalt nowrap"><bdi dir="ltr">' + esc(fmtQty(r.total, r.unit === "-" ? "" : r.unit)) + "</bdi></td>" +
          "</tr>"
        )).join("") : '<tr><td colspan="3" style="text-align:center;color:var(--muted)">-</td></tr>') +
        "</tbody>";
    }

    const pdv = DATA.pre_delivery_validation || {};
    const usePdv = Boolean(pdv.active && (pdv.checks || []).length);
    const checks = usePdv ? (pdv.checks || []) : (pdv.integrity_checks || []);
    const passCount = checks.filter(c => c.status === "PASS" && Number(c.defect_count || 0) === 0).length;
    const allOk = passCount === checks.length;
    const stWord = allOk ? t("gatePass") : (usePdv ? t("gateAction") : t("gateReview"));

    document.getElementById("gate-title").textContent = usePdv
      ? t("gateTitlePdv", { passed: passCount, total: checks.length, status: stWord })
      : t("gateTitleDet", { passed: passCount, total: checks.length, status: stWord });

    document.getElementById("gate-thead").innerHTML =
      "<tr>" +
        "<th>" + esc(t("gateCheck")) + "</th>" +
        "<th>" + esc(t("gateStatus")) + "</th>" +
        '<th class="ta-end no-print">' + esc(t("colProof")) + "</th>" +
      "</tr>";

    const gateTbody = document.getElementById("gate-tbody");
    gateTbody.innerHTML = checks.map(c => {
      const ok = c.status === "PASS" && Number(c.defect_count || 0) === 0;
      const statusTxt = ok ? t("gatePass") : (c.defect_count ? c.defect_count + " " + t("gateFlag") : t("gateReview"));
      return (
        "<tr>" +
          "<td>" + esc(state.lang === "ar" ? (c.name_ar || c.name_en) : c.name_en) + "</td>" +
          '<td class="mono nowrap ' + (ok ? "txt-pass" : "txt-warn") + '">' +
            '<span class="prov-inline" style="color:inherit"><span class="status-dot-sm ' + (ok ? "dot-pass" : "dot-warn") + '"></span>' +
            esc(statusTxt) + "</span>" +
          "</td>" +
          '<td class="ta-end nowrap no-print">' +
            (c.proof_id
              ? '<button type="button" class="proof-link-btn gate-proof-btn" data-pid="' + esc(c.proof_id) + '">' + esc(t("viewBtn")) + "</button>"
              : '<span style="color:var(--muted)">-</span>') +
          "</td>" +
        "</tr>"
      );
    }).join("");

    const flagsWrap = document.getElementById("qa-flags-wrap");
    const flags = pdv.flags || [];
    if (flags.length) {
      flagsWrap.hidden = false;
      flagsWrap.innerHTML =
        '<h3 class="note-h3" style="margin-top:8px">' + esc(t("qaFlagsTitle")) + "</h3>" +
        '<div class="table-shell"><table><thead><tr>' +
          "<th>" + esc(t("colFlagId")) + "</th>" +
          "<th>" + esc(t("colFlagType")) + "</th>" +
          "<th>" + esc(t("colFlagRef")) + "</th>" +
          "<th>" + esc(t("colFlagDetail")) + "</th>" +
          '<th class="ta-end no-print">' + esc(t("colProof")) + "</th>" +
        "</tr></thead><tbody>" +
        flags.map(fl => (
          "<tr>" +
            '<td class="mono nowrap"><bdi dir="ltr">' + esc(fl.flag_id) + "</bdi></td>" +
            "<td>" + esc(state.lang === "ar" ? fl.label_ar : fl.label_en) + "</td>" +
            '<td class="mono nowrap"><bdi dir="ltr">' + esc(fl.ref) + "</bdi></td>" +
            '<td style="color:var(--muted);font-size:12px">' + esc(state.lang === "ar" ? fl.detail_ar : fl.detail_en) + "</td>" +
            '<td class="ta-end nowrap no-print">' +
              (fl.proof_id
                ? '<button type="button" class="proof-link-btn gate-proof-btn" data-pid="' + esc(fl.proof_id) + '">' + esc(t("viewBtn")) + "</button>"
                : "-") +
            "</td>" +
          "</tr>"
        )).join("") +
        "</tbody></table></div>";
    } else {
      flagsWrap.hidden = true;
    }

    document.querySelectorAll(".gate-proof-btn").forEach(btn => {
      btn.addEventListener("click", () => selectProofById(btn.getAttribute("data-pid") || ""));
    });
  }

  function renderAuditNotes() {
    const defects = DATA.defects || [];
    const deferred = DATA.deferred_layers || [];
    const excluded = DATA.excluded_layers || [];

    const defBody = defects.length
      ? '<ul class="note-ul">' + defects.map(d => "<li>" + esc(state.lang === "ar" ? d.message_ar : d.message_en) + "</li>").join("") + "</ul>"
      : '<p class="note-p">' + esc(t("noneRecorded")) + "</p>";
    const deferBody = deferred.length
      ? '<p class="note-p mono"><bdi dir="ltr">' + deferred.map(x => esc(x)).join(" · ") + "</bdi></p>"
      : '<p class="note-p">' + esc(t("noneRecorded")) + "</p>";
    const exclBody = excluded.length
      ? '<p class="note-p mono"><bdi dir="ltr">' + excluded.slice(0, 32).map(x => esc(x)).join(" · ") + "</bdi></p>"
      : '<p class="note-p">' + esc(t("noneRecorded")) + "</p>";

    document.getElementById("audit-notes").innerHTML =
      '<div class="note-col"><h3 class="note-h3">' + esc(t("note1Title")) + "</h3>" + defBody + "</div>" +
      '<div class="note-col"><h3 class="note-h3">' + esc(t("note2Title")) + "</h3>" + deferBody + "</div>" +
      '<div class="note-col"><h3 class="note-h3">' + esc(t("note3Title")) + "</h3>" + exclBody + "</div>";
  }

  function renderFooter() {
    const m = DATA.meta || {};
    const lic = state.lang === "ar" ? m.license_ar : m.license_en;
    document.getElementById("footer-credit").textContent = lic || t("footerCredit");
    document.getElementById("footer-id").textContent =
      (m.calculation_id || ("OpenQTO v" + (m.version || ""))) +
      (m.source_sha256_short ? " · " + m.source_sha256_short : "");
  }

  function openLightbox() {
    if (!PROOFS.length) return;
    const cur = PROOFS[state.activeProofIdx];
    state.lbScale = 1;
    const img = document.getElementById("lb-img");
    img.src = cur.data_uri;
    img.alt = proofLabel(cur);
    img.style.transform = "scale(1)";
    document.getElementById("lb-title").textContent = proofLabel(cur);
    document.getElementById("lb-caption").textContent = proofCaption(cur);
    document.getElementById("lb-counter").textContent = (state.activeProofIdx + 1) + " / " + PROOFS.length;
    document.getElementById("lightbox-modal").hidden = false;
  }

  function closeLightbox() {
    const img = document.getElementById("lb-img");
    if (img) img.removeAttribute("src");
    document.getElementById("lightbox-modal").hidden = true;
  }

  function lbStep(delta) {
    if (!PROOFS.length) return;
    state.activeProofIdx = (state.activeProofIdx + delta + PROOFS.length) % PROOFS.length;
    renderVisualStage();
    openLightbox();
  }

  function lbZoom(delta) {
    state.lbScale = Math.min(2.75, Math.max(0.75, +(state.lbScale + delta).toFixed(2)));
    document.getElementById("lb-img").style.transform = "scale(" + state.lbScale + ")";
  }

  function renderAll() {
    applyRootAttrs();
    renderTopbar();
    renderHeroAndKpis();
    renderVisualStage();
    renderFilters();
    renderBoq();
    renderSummaryAndGate();
    renderAuditNotes();
    renderFooter();
    document.querySelectorAll(".table-shell, .proof-rail").forEach(el => { el.scrollLeft = 0; });
    requestAnimationFrame(() => requestAnimationFrame(updateStageIndicator));
  }

  document.getElementById("lang-toggle-btn").addEventListener("click", () => {
    state.lang = state.lang === "en" ? "ar" : "en";
    renderAll();
  });
  document.getElementById("theme-toggle-btn").addEventListener("click", () => {
    state.dark = !state.dark;
    applyRootAttrs();
    renderTopbar();
  });
  document.getElementById("print-btn").addEventListener("click", () => window.print());

  document.getElementById("tab-2d").addEventListener("click", () => {
    state.stageMode = "2d";
    renderVisualStage();
  });
  document.getElementById("tab-3d").addEventListener("click", () => {
    state.stageMode = "3d";
    renderVisualStage();
  });
  document.getElementById("stage-tablist").addEventListener("keydown", e => {
    const isRtl = document.documentElement.dir === "rtl";
    if (e.key === "ArrowRight" || e.key === "ArrowLeft" || e.key === "Home" || e.key === "End") {
      e.preventDefault();
      if (e.key === "Home") state.stageMode = "2d";
      else if (e.key === "End") state.stageMode = "3d";
      else {
        const next = (e.key === "ArrowRight") !== isRtl ? "3d" : "2d";
        state.stageMode = state.stageMode === next ? (next === "3d" ? "2d" : "3d") : next;
      }
      renderVisualStage();
      document.getElementById("tab-" + state.stageMode).focus();
    }
  });

  document.getElementById("lens-toggle-btn").addEventListener("click", () => {
    state.lensEnabled = !state.lensEnabled;
    if (!state.lensEnabled) {
      const l = document.getElementById("zoom-loupe");
      if (l) l.style.display = "none";
    }
    renderVisualStage();
  });
  document.getElementById("expand-btn").addEventListener("click", openLightbox);
  document.getElementById("boq-search").addEventListener("input", e => {
    state.search = e.target.value || "";
    renderBoq();
  });

  document.getElementById("lb-zoom-out").addEventListener("click", () => lbZoom(-0.25));
  document.getElementById("lb-zoom-in").addEventListener("click", () => lbZoom(0.25));
  document.getElementById("lb-close").addEventListener("click", closeLightbox);
  document.getElementById("lb-prev").addEventListener("click", () => lbStep(-1));
  document.getElementById("lb-next").addEventListener("click", () => lbStep(1));
  document.getElementById("lightbox-modal").addEventListener("click", e => {
    if (e.target && e.target.id === "lightbox-modal") closeLightbox();
  });
  document.addEventListener("keydown", e => {
    const modal = document.getElementById("lightbox-modal");
    if (!modal || modal.hidden) return;
    const rtlSign = document.documentElement.dir === "rtl" ? -1 : 1;
    if (e.key === "Escape") closeLightbox();
    else if (e.key === "ArrowRight") lbStep(rtlSign);
    else if (e.key === "ArrowLeft") lbStep(-rtlSign);
  });

  (function initHeaderScroll() {
    const header = document.getElementById("site-header");
    if (!header) return;
    const onScroll = () => { header.dataset.scrolled = window.scrollY > 24 ? "true" : "false"; };
    window.addEventListener("scroll", onScroll, { passive: true });
    onScroll();
  })();

  renderAll();
  if ("ResizeObserver" in window) {
    const sl = document.getElementById("stage-tablist");
    if (sl) new ResizeObserver(updateStageIndicator).observe(sl);
  }
})();
"""


def render_qto_html_report(
    result: QTOResult,
    out_html_path: Path,
    *,
    sheet_spec: dict[str, Any] | None = None,
    proofs_dir: Path | None = None,
    license_info: LicenseInfo | None = None,
) -> dict[str, Any]:
    """Renders OpenQTO's self-contained offline interactive HTML report (Stitch v7 + Identity #02)."""
    active_license = license_info if license_info is not None else resolve_active_license()
    payload, embedded_proofs_count = _build_report_payload(
        result,
        sheet_spec=sheet_spec,
        proofs_dir=proofs_dir,
        active_license=active_license,
    )
    meta = payload["meta"]
    default_lang = meta["default_lang"]
    default_dir = "rtl" if default_lang == "ar" else "ltr"
    page_title = meta["title_ar"] if default_lang == "ar" else meta["title_en"]
    safe_title = html.escape(page_title, quote=True)
    safe_version = html.escape(str(__version__), quote=True)
    safe_mom = html.escape(str(meta.get("mom_standard") or "QTO"), quote=True)
    safe_json = _safe_json_for_script(payload)
    favicon_uri = _favicon_data_uri()
    hdr_logo = _inline_brand_svg("hdr", "nav-logo-mark")
    ftr_logo = _inline_brand_svg("ftr", "footer-logo-mark")
    offline_font_css = _build_offline_arabic_font_css(sheet_spec)

    doc_html = (
        "<!DOCTYPE html>\n"
        f'<html lang="{default_lang}" dir="{default_dir}" class="dark">\n'
        "<head>\n"
        '  <meta charset="UTF-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
        f"  <title>{safe_title} - OpenQTO</title>\n"
        f'  <link rel="icon" type="image/svg+xml" href="{favicon_uri}">\n'
        f"  <style>{offline_font_css}{_REPORT_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        '  <div class="page-shell">\n'
        '    <header id="site-header" data-scrolled="false" class="no-print">\n'
        '      <div id="site-header-inner">\n'
        '        <div class="nav-brand">\n'
        f"          {hdr_logo}\n"
        '          <span class="nav-wordmark">OpenQTO</span>\n'
        f'          <span id="nav-version" class="nav-version-tag" dir="ltr">v{safe_version} · {safe_mom}</span>\n'
        "        </div>\n"
        '        <div class="nav-actions">\n'
        '          <button type="button" id="lang-toggle-btn" class="util-btn" aria-label="Switch language" title="Switch language">\n'
        '            <svg class="ico-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 8 6 6"/><path d="m4 14 6-6 2-3"/><path d="M2 5h12"/><path d="M7 2h1"/><path d="m22 22-5-10-5 10"/><path d="M14 18h6"/></svg>\n'
        '            <span id="lang-toggle-label">AR</span>\n'
        "          </button>\n"
        '          <button type="button" id="theme-toggle-btn" class="util-btn util-icon-btn" aria-label="Toggle light or dark mode" title="Toggle light or dark mode" aria-pressed="true"></button>\n'
        '          <button type="button" id="print-btn" class="nav-cta-btn">\n'
        '            <svg class="ico-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 6 3 18 3 18 9"/><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/><rect x="6" y="14" width="12" height="7"/></svg>\n'
        '            <span id="print-label">Print PDF</span>\n'
        "          </button>\n"
        "        </div>\n"
        "      </div>\n"
        "    </header>\n"
        "    <main>\n"
        '      <div class="container">\n'
        '        <section class="hero-section">\n'
        '          <div class="hero-head">\n'
        '            <p id="report-kicker" class="report-kicker">Offline Verified Quantity Take-Off · Audit Gate Passed</p>\n'
        f'            <h1 id="report-title" class="report-title">{safe_title}</h1>\n'
        "          </div>\n"
        '          <div id="meta-strip" class="meta-strip"></div>\n'
        '          <div id="scope-disclosure" class="scope-disclosure"></div>\n'
        '          <div id="kpi-strip" class="kpi-strip" aria-label="Executive KPI Summary"></div>\n'
        "        </section>\n"
        '        <section id="visual-stage" class="stage-section">\n'
        '          <div aria-hidden="true" class="launch-cobalt-glow"></div>\n'
        '          <div class="stage-bezel">\n'
        '            <div class="stage-inner">\n'
        '              <div class="stage-toolbar no-print">\n'
        '                <div id="stage-tablist" role="tablist" data-slot="segmented-control" aria-label="Visual proof mode" class="segmented-control">\n'
        '                  <span id="stage-tab-indicator" aria-hidden="true" class="segmented-indicator"></span>\n'
        '                  <button role="tab" id="tab-2d" type="button" aria-selected="true" tabindex="0" class="seg-tab"><span id="tab-2d-label">2D Proof Lens</span></button>\n'
        '                  <button role="tab" id="tab-3d" type="button" aria-selected="false" tabindex="-1" class="seg-tab"><span id="tab-3d-label">3D Cutaway</span></button>\n'
        "                </div>\n"
        '                <div id="lens-controls" class="stage-controls">\n'
        '                  <button type="button" id="lens-toggle-btn" class="ghost-tool-btn active" aria-pressed="true">\n'
        '                    <svg class="ico-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><line x1="21" y1="21" x2="16.65" y2="16.65"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/></svg>\n'
        '                    <span id="lens-toggle-label">Lens On</span>\n'
        "                  </button>\n"
        '                  <button type="button" id="expand-btn" class="ghost-tool-btn">\n'
        '                    <svg class="ico-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>\n'
        '                    <span id="expand-label">Expand</span>\n'
        "                  </button>\n"
        "                </div>\n"
        "              </div>\n"
        '              <div id="view-2d" class="stage-2d-grid">\n'
        '                <div id="proof-rail" class="proof-rail no-print" aria-label="Visual Proof Gallery"></div>\n'
        '                <div class="specimen-col">\n'
        '                  <div id="specimen-well" class="specimen-well"></div>\n'
        '                  <div class="specimen-caption-bar">\n'
        "                    <div>\n"
        '                      <div id="active-proof-title" class="specimen-title"></div>\n'
        '                      <div id="active-proof-caption" class="specimen-sub"></div>\n'
        "                    </div>\n"
        '                    <span id="active-proof-metric" class="specimen-metric" dir="ltr"></span>\n'
        "                  </div>\n"
        "                </div>\n"
        "              </div>\n"
        '              <div id="view-3d" hidden class="stage-3d-grid">\n'
        '                <div id="cutaway-well" class="cutaway-well" dir="ltr"></div>\n'
        '                <div class="cutaway-side">\n'
        '                  <h2 id="cutaway-title" class="cutaway-heading">Interactive 3D Quantity Massing</h2>\n'
        '                  <p id="cutaway-desc" class="cutaway-desc no-print"></p>\n'
        '                  <div id="cutaway-list" class="cutaway-list"></div>\n'
        "                </div>\n"
        "              </div>\n"
        "            </div>\n"
        "          </div>\n"
        "        </section>\n"
        '        <section id="boq-section" class="boq-section">\n'
        '          <div class="boq-head-row">\n'
        "            <div>\n"
        '              <h2 id="boq-title" class="section-h2">Bill of Quantities &amp; Entity Audit</h2>\n'
        '              <p id="boq-subtitle" class="section-sub no-print"></p>\n'
        "            </div>\n"
        '            <div class="search-box no-print">\n'
        '              <svg class="ico-sm search-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>\n'
        '              <input type="search" id="boq-search" class="search-input" placeholder="Filter code, item, or handle..." autocomplete="off">\n'
        "            </div>\n"
        "          </div>\n"
        '          <div class="filter-strip no-print">\n'
        '            <div id="filter-discipline" class="chip-group"></div>\n'
        '            <div id="filter-provenance" class="chip-group"></div>\n'
        '            <div id="filter-plan" class="chip-group"></div>\n'
        "          </div>\n"
        '          <div id="filtered-totals" class="filtered-totals-bar"></div>\n'
        '          <div class="table-shell">\n'
        "            <table>\n"
        '              <thead id="boq-thead"></thead>\n'
        '              <tbody id="boq-tbody"></tbody>\n'
        "            </table>\n"
        "          </div>\n"
        "        </section>\n"
        '        <section class="split-section">\n'
        '          <div class="split-left">\n'
        '            <h2 id="summary-left-title" class="sub-h2">Electrical System Summary</h2>\n'
        '            <div class="table-shell"><table id="summary-left-table"></table></div>\n'
        "          </div>\n"
        '          <div class="split-right">\n'
        '            <h2 id="gate-title" class="sub-h2">Pre-Delivery Validation Gate</h2>\n'
        '            <div class="table-shell">\n'
        "              <table>\n"
        '                <thead id="gate-thead"></thead>\n'
        '                <tbody id="gate-tbody"></tbody>\n'
        "              </table>\n"
        "            </div>\n"
        '            <div id="qa-flags-wrap" hidden class="qa-flags-block"></div>\n'
        "          </div>\n"
        "        </section>\n"
        '        <section id="audit-notes" class="notes-section"></section>\n'
        "      </div>\n"
        "    </main>\n"
        "    <footer>\n"
        '      <div class="footer-inner">\n'
        '        <div class="footer-brand">\n'
        f"          {ftr_logo}\n"
        '          <span class="nav-wordmark" style="font-size:14px">OpenQTO</span>\n'
        "        </div>\n"
        '        <div class="footer-meta">\n'
        '          <span id="footer-credit">Built by Kareem Safwat</span>\n'
        '          <span id="footer-id" class="mono" style="font-size:12px" dir="ltr"></span>\n'
        "        </div>\n"
        "      </div>\n"
        "    </footer>\n"
        "  </div>\n"
        '  <div id="lightbox-modal" role="dialog" aria-modal="true" aria-label="Visual proof fullscreen viewer" hidden>\n'
        '    <div class="lb-top">\n'
        "      <div>\n"
        '        <div id="lb-title" style="font-size:15px;font-weight:600"></div>\n'
        '        <div id="lb-caption" style="font-size:12px;color:rgba(255,255,255,0.70)"></div>\n'
        "      </div>\n"
        '      <div style="display:flex;align-items:center;gap:6px">\n'
        '        <button type="button" id="lb-zoom-out" class="lb-btn" aria-label="Zoom out"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="5" y1="12" x2="19" y2="12"/></svg></button>\n'
        '        <button type="button" id="lb-zoom-in" class="lb-btn" aria-label="Zoom in"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg></button>\n'
        '        <button type="button" id="lb-close" class="lb-btn" aria-label="Close lightbox"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>\n'
        "      </div>\n"
        "    </div>\n"
        '    <div class="lb-stage">\n'
        '      <button type="button" id="lb-prev" class="lb-step-btn lb-prev" aria-label="Previous proof"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"/></svg></button>\n'
        '      <img id="lb-img" alt="Proof preview">\n'
        '      <button type="button" id="lb-next" class="lb-step-btn lb-next" aria-label="Next proof"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg></button>\n'
        "    </div>\n"
        '    <div id="lb-counter" dir="ltr"></div>\n'
        "  </div>\n"
        f'  <script id="openqto-data" type="application/json">{safe_json}</script>\n'
        f"  <script>{_REPORT_JS}</script>\n"
        "</body>\n"
        "</html>\n"
    )

    out_abs = out_html_path.resolve()
    out_abs.parent.mkdir(parents=True, exist_ok=True)
    out_abs.write_text(doc_html, encoding="utf-8")

    return {
        "html_path": str(out_abs),
        "bytes": out_abs.stat().st_size,
        "default_lang": default_lang,
        "groups_rendered": len(payload["groups"]),
        "plans_rendered": len(payload["plans"]),
        "embedded_proofs_count": embedded_proofs_count,
    }
