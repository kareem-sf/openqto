"""Zero-dependency offline Ed25519 commercial license verification for OpenQTO.

Design goals:
- 100% pure Python stdlib (no C extensions or extra pip dependencies) so it works
  identically inside ChatGPT, Claude, and Gemini offline sandboxes as well as local CLIs.
- Zero network calls, zero telemetry, zero hard blocking: a missing, expired, or invalid
  license never interrupts a QTO calculation; it only controls the Excel edition footer
  and license attribution metadata.
- True Perpetual Fallback: licenses remain valid indefinitely for any OpenQTO release
  whose release date is on or before ``updates_until``.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import secrets
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from . import __release_date__, __version__

LICENSE_SCHEMA = "openqto-license-v1"
LICENSE_TOKEN_PREFIX = "OPENQTO-LIC-"
DEFAULT_LICENSE_FILENAME = "openqto-license.json"
AUTHOR_NAME = "Kareem Safwat"
AUTHOR_WEBSITE = "https://kareemsafwat.com"
AUTHOR_DOMAIN = "kareemsafwat.com"
COPYRIGHT_NOTICE = f"© 2026 {AUTHOR_NAME} ({AUTHOR_WEBSITE})"
COPYRIGHT_NOTICE_COMPACT = f"© 2026 {AUTHOR_NAME} ({AUTHOR_DOMAIN})"
COPYRIGHT_WATERMARK_LINE = f"© 2026 {AUTHOR_NAME} · {AUTHOR_DOMAIN}"

# Official Ed25519 public verification key (32 bytes, URL-safe base64 without padding).
# Maintainer generates their private signing key offline via:
#     python scripts/issue_license.py keygen --out .openqto_signing_key.json
# and pastes the resulting public key here before issuing commercial releases.
OFFICIAL_PUBLIC_KEY_B64 = "Sra83ukxykH6IrGZDR4eW0T9nVT0AAYN2dqqosrh46Y"

TIER_LABELS_EN: dict[str, str] = {
    "small_office": "Small Office",
    "company": "Company",
    "enterprise": "Enterprise",
}

TIER_LABELS_AR: dict[str, str] = {
    "small_office": "مكتب هندسي",
    "company": "شركة",
    "enterprise": "مؤسسة",
}

# ---------------------------------------------------------------------------
# Pure-Python RFC 8032 Ed25519 implementation (stdlib hashlib only)
# ---------------------------------------------------------------------------

_P = (1 << 255) - 19
_L = (1 << 252) + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _ed_xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = (x * _I) % _P
    if x % 2 != 0:
        x = _P - x
    return x


_BY = (4 * pow(5, _P - 2, _P)) % _P
_BX = _ed_xrecover(_BY)
_B: tuple[int, int, int, int] = (_BX % _P, _BY % _P, 1, (_BX * _BY) % _P)
_IDENTITY: tuple[int, int, int, int] = (0, 1, 1, 0)


def _point_add(
    p1: tuple[int, int, int, int],
    p2: tuple[int, int, int, int],
) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * _D * t1 * t2) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _point_double(p: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x1, y1, z1, _ = p
    a = (x1 * x1) % _P
    b = (y1 * y1) % _P
    c = (2 * z1 * z1) % _P
    h = (a + b) % _P
    e = (h - ((x1 + y1) * (x1 + y1))) % _P
    g = (a - b) % _P
    f = (c + g) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _scalar_mult(p: tuple[int, int, int, int], e: int) -> tuple[int, int, int, int]:
    q = _IDENTITY
    acc = p
    n = e
    while n > 0:
        if n & 1:
            q = _point_add(q, acc)
        acc = _point_double(acc)
        n >>= 1
    return q


def _point_equal(p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]) -> bool:
    x1, y1, z1, _ = p1
    x2, y2, z2, _ = p2
    if (x1 * z2 - x2 * z1) % _P != 0:
        return False
    return (y1 * z2 - y2 * z1) % _P == 0


def _encode_point(p: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = p
    z_inv = pow(z, _P - 2, _P)
    ax = (x * z_inv) % _P
    ay = (y * z_inv) % _P
    out = bytearray(ay.to_bytes(32, "little"))
    if ax & 1:
        out[31] |= 0x80
    return bytes(out)


def _decode_point(raw: bytes) -> tuple[int, int, int, int] | None:
    if len(raw) != 32:
        return None
    y_int = int.from_bytes(raw, "little")
    sign = (y_int >> 255) & 1
    y = y_int & ((1 << 255) - 1)
    if y >= _P:
        return None
    u = (y * y - 1) % _P
    v = (_D * y * y + 1) % _P
    v3 = (v * v * v) % _P
    v7 = (v3 * v3 * v) % _P
    x = (u * v3 * pow((u * v7) % _P, (_P - 5) // 8, _P)) % _P
    vx2 = (v * x * x) % _P
    if vx2 != u:
        if vx2 == (-u) % _P:
            x = (x * _I) % _P
        else:
            return None
    if x == 0 and sign == 1:
        return None
    if (x & 1) != sign:
        x = _P - x
    return (x, y, 1, (x * y) % _P)


def _clamp_seed(seed: bytes) -> tuple[int, bytes]:
    if len(seed) != 32:
        raise ValueError("Ed25519 private seed must be exactly 32 bytes")
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def ed25519_generate_keypair() -> tuple[bytes, bytes]:
    """Generates a cryptographically random Ed25519 (private_seed_32b, public_key_32b) pair."""
    seed = secrets.token_bytes(32)
    return seed, ed25519_public_from_seed(seed)


def ed25519_public_from_seed(seed: bytes) -> bytes:
    """Derives the 32-byte Ed25519 public key from a 32-byte private seed."""
    a, _ = _clamp_seed(seed)
    return _encode_point(_scalar_mult(_B, a))


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    """Signs ``message`` with a 32-byte Ed25519 private seed (RFC 8032)."""
    a, prefix = _clamp_seed(seed)
    pub = _encode_point(_scalar_mult(_B, a))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    r_bytes = _encode_point(_scalar_mult(_B, r))
    k = int.from_bytes(hashlib.sha512(r_bytes + pub + message).digest(), "little") % _L
    s = (r + k * a) % _L
    return r_bytes + s.to_bytes(32, "little")


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verifies a 64-byte Ed25519 signature over ``message`` using a 32-byte public key."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    a_pt = _decode_point(public_key)
    r_pt = _decode_point(signature[:32])
    if a_pt is None or r_pt is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _L:
        return False
    k = int.from_bytes(hashlib.sha512(signature[:32] + public_key + message).digest(), "little") % _L
    lhs = _scalar_mult(_B, s)
    rhs = _point_add(r_pt, _scalar_mult(a_pt, k))
    return _point_equal(lhs, rhs)


# ---------------------------------------------------------------------------
# License serialization, signing, and offline verification
# ---------------------------------------------------------------------------


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64u_decode(text: str) -> bytes:
    cleaned = text.strip()
    pad = "=" * ((4 - len(cleaned) % 4) % 4)
    return base64.urlsafe_b64decode(cleaned + pad)


def canonical_license_bytes(payload: dict[str, Any]) -> bytes:
    """Produces deterministic canonical UTF-8 JSON bytes excluding the signature field."""
    unsigned = {k: v for k, v in payload.items() if k != "signature"}
    return json.dumps(unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def encode_license_token(license_doc: dict[str, Any]) -> str:
    """Encodes a signed license dict as a copy-pasteable ``OPENQTO-LIC-...`` token."""
    raw = json.dumps(license_doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"{LICENSE_TOKEN_PREFIX}{_b64u_encode(raw)}"


def decode_license_input(raw_text: str) -> dict[str, Any]:
    """Parses either a raw JSON license document or an ``OPENQTO-LIC-...`` token."""
    s = raw_text.strip()
    if s.startswith(LICENSE_TOKEN_PREFIX):
        encoded = s[len(LICENSE_TOKEN_PREFIX) :]
        decoded = _b64u_decode(encoded).decode("utf-8")
        obj = json.loads(decoded)
    else:
        obj = json.loads(s)
    if not isinstance(obj, dict):
        raise ValueError("License payload must be a JSON object")
    return obj


def create_signed_license(
    private_seed_b64: str,
    *,
    licensee: str,
    tier: str = "small_office",
    license_id: str,
    max_engineers: int | None = None,
    issued_at: str | None = None,
    updates_until: str | None = None,
    perpetual_fallback: bool = True,
) -> dict[str, Any]:
    """Creates and cryptographically signs an offline OpenQTO commercial license document."""
    tier_norm = tier.strip().lower()
    if tier_norm not in TIER_LABELS_EN:
        raise ValueError(f"Unsupported tier '{tier}'. Expected one of: {', '.join(TIER_LABELS_EN)}")
    org = licensee.strip()
    if not org:
        raise ValueError("licensee must be a non-empty company/office name")
    lic_id = license_id.strip()
    if not lic_id:
        raise ValueError("license_id must be non-empty")

    today = date.today()
    issued_str = issued_at or today.isoformat()
    if updates_until is None:
        try:
            next_year = date(today.year + 1, today.month, today.day)
        except ValueError:
            next_year = date(today.year + 1, today.month, 28)
        updates_str = next_year.isoformat()
    else:
        updates_str = updates_until

    # Validate ISO dates cleanly
    date.fromisoformat(issued_str)
    if updates_str:
        date.fromisoformat(updates_str)

    if max_engineers is None:
        max_engineers = 5 if tier_norm == "small_office" else (20 if tier_norm == "company" else 0)

    payload: dict[str, Any] = {
        "schema": LICENSE_SCHEMA,
        "license_id": lic_id,
        "licensee": org,
        "tier": tier_norm,
        "max_engineers": int(max_engineers),
        "issued_at": issued_str,
        "updates_until": updates_str,
        "perpetual_fallback": bool(perpetual_fallback),
    }
    seed = _b64u_decode(private_seed_b64)
    sig = ed25519_sign(seed, canonical_license_bytes(payload))
    payload["signature"] = _b64u_encode(sig)
    return payload


@dataclass(frozen=True)
class LicenseInfo:
    """Resolved runtime licensing state (offline, non-blocking)."""

    status: str  # FREE_NONCOMMERCIAL_SOLO, COMMERCIAL_ACTIVE, COMMERCIAL_PERPETUAL_RENEWAL_NEEDED, or INVALID
    is_commercial: bool
    licensee: str = ""
    tier: str = ""
    license_id: str = ""
    max_engineers: int = 0
    issued_at: str = ""
    updates_until: str = ""
    perpetual_fallback: bool = True
    source: str = "none"
    error: str = ""

    def to_public_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": self.status,
            "is_commercial": self.is_commercial,
            "openqto_version": __version__,
            "release_date": __release_date__,
            "source": self.source,
        }
        if self.licensee:
            out["licensee"] = self.licensee
        if self.tier:
            out["tier"] = self.tier
        if self.license_id:
            out["license_id"] = self.license_id
        if self.max_engineers:
            out["max_engineers"] = self.max_engineers
        if self.issued_at:
            out["issued_at"] = self.issued_at
        if self.updates_until:
            out["updates_until"] = self.updates_until
        if self.error:
            out["error"] = self.error
        return out

    def excel_footer_text(self, *, rtl: bool = False) -> str:
        """Returns single-line attribution text matching this license state (kept for compatibility & metadata)."""
        if self.status == "COMMERCIAL_ACTIVE":
            if rtl:
                tier_lbl = TIER_LABELS_AR.get(self.tier, "تجارية")
                return f"مرخّص لـ: {self.licensee} (رخصة {tier_lbl}، رقم: {self.license_id}) - OpenQTO"
            tier_lbl = TIER_LABELS_EN.get(self.tier, "Commercial")
            return f"Licensed to: {self.licensee} ({tier_lbl} License, ID: {self.license_id}) - OpenQTO"

        if self.status == "COMMERCIAL_PERPETUAL_RENEWAL_NEEDED":
            if rtl:
                return (
                    f"مرخّص لـ: {self.licensee} (رقم: {self.license_id})، انتهت فترة التحديثات في {self.updates_until}؛ "
                    "جدّد للإصدارات الأحدث أو استمر على النسخ المشمولة في سنتك"
                )
            return (
                f"Licensed to: {self.licensee} (ID: {self.license_id}), update term ended {self.updates_until}; "
                "renew for newer releases or continue using eligible earlier versions"
            )

        if rtl:
            return (
                "تم الإنشاء بواسطة OpenQTO - النسخة المجانية للاستخدام الشخصي والمستقل فقط "
                "(استخدام المكاتب والشركات يتطلب رخصة تجارية)"
            )
        return (
            "Generated with OpenQTO - Free Personal & Solo Edition "
            "(Commercial office or company use requires a license)"
        )

    def print_footer_text(self, *, rtl: bool = False) -> str:
        """Returns compact page footer text for Excel print / PDF export."""
        if self.status == "COMMERCIAL_ACTIVE":
            if rtl:
                return f"مرخّص لـ: {self.licensee} ({self.license_id}) · OpenQTO · {COPYRIGHT_NOTICE_COMPACT}"
            return f"Licensed to: {self.licensee} ({self.license_id}) · OpenQTO · {COPYRIGHT_NOTICE_COMPACT}"
        if self.status == "COMMERCIAL_PERPETUAL_RENEWAL_NEEDED":
            if rtl:
                return (
                    f"مرخّص لـ: {self.licensee} ({self.license_id})، انتهت التحديثات في {self.updates_until}"
                    f" · {COPYRIGHT_NOTICE_COMPACT}"
                )
            return (
                f"Licensed to: {self.licensee} ({self.license_id}), updates ended {self.updates_until}"
                f" · {COPYRIGHT_NOTICE_COMPACT}"
            )
        if rtl:
            return f"OpenQTO · النسخة المجانية للاستخدام الشخصي والمستقل · {COPYRIGHT_NOTICE_COMPACT}"
        return f"OpenQTO · Free Personal & Solo Edition · {COPYRIGHT_NOTICE_COMPACT}"

    def watermark_lines(self) -> tuple[str, str, str] | None:
        """Returns subtle background watermark lines for Free Edition, or None for an active Commercial License."""
        if self.is_commercial:
            return None
        return ("OpenQTO", "Free Personal & Solo Edition", COPYRIGHT_WATERMARK_LINE)

    def proof_stamp_text(self) -> str | None:
        """Returns compact corner attribution text for visual proof PNGs in Free Edition, or None for Commercial."""
        if self.is_commercial:
            return None
        return f"OpenQTO | {COPYRIGHT_WATERMARK_LINE} | Free Personal & Solo Edition"

    def png_metadata(self, *, group_key: str = "") -> dict[str, str]:
        """Builds embedded PNG tEXt provenance metadata attached to every visual proof image."""
        licensee_lbl = self.licensee or "Personal / Solo Freelancer"
        lic_id_lbl = self.license_id or "NONE"
        if self.is_commercial:
            notice = f"Licensed to {self.licensee} ({self.license_id}) - OpenQTO Commercial License"
        elif self.status == "COMMERCIAL_PERPETUAL_RENEWAL_NEEDED":
            notice = (
                f"Licensed to {self.licensee} ({self.license_id}) - "
                f"Perpetual fallback eligible through {self.updates_until}"
            )
        else:
            notice = "OpenQTO Free Personal & Solo Edition - Commercial office use requires a license"

        meta: dict[str, str] = {
            "Software": f"OpenQTO {__version__}",
            "Author": AUTHOR_NAME,
            "OpenQTO_Version": __version__,
            "OpenQTO_Release_Date": __release_date__,
            "OpenQTO_Edition": self.status,
            "OpenQTO_Licensee": licensee_lbl,
            "OpenQTO_License_ID": lic_id_lbl,
            "Copyright": f"{COPYRIGHT_NOTICE} - {notice}",
            "Comment": f"{notice} - {COPYRIGHT_NOTICE}" + (f" (Group: {group_key})" if group_key else ""),
        }
        return meta

    def provenance_properties(
        self,
        *,
        calculation_id: str = "",
        source_files: Sequence[str] = (),
        source_sha256: str = "",
        mom_standard: str = "",
        unit_scale_to_m: float | None = None,
        generated_utc: str | None = None,
    ) -> dict[str, str]:
        """Builds structured forensic provenance properties embedded into Excel custom.xml and the veryHidden audit tab."""
        gen_ts = generated_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        src_list = ", ".join(Path(p).name for p in source_files if str(p).strip())
        licensee_lbl = self.licensee or "Personal / Solo Freelancer"
        lic_id_lbl = self.license_id or "NONE"
        tier_lbl = self.tier or ("free_personal_solo" if not self.is_commercial else "commercial")
        notice = self.excel_footer_text(rtl=False)

        props: dict[str, str] = {
            "OpenQTO_Version": __version__,
            "OpenQTO_Release_Date": __release_date__,
            "OpenQTO_Author": AUTHOR_NAME,
            "OpenQTO_Copyright": COPYRIGHT_NOTICE,
            "OpenQTO_Edition": self.status,
            "OpenQTO_Is_Commercial": "true" if self.is_commercial else "false",
            "OpenQTO_Licensee": licensee_lbl,
            "OpenQTO_License_ID": lic_id_lbl,
            "OpenQTO_License_Tier": tier_lbl,
            "OpenQTO_Updates_Until": self.updates_until or "NONE",
            "OpenQTO_Calculation_ID": calculation_id or "NONE",
            "OpenQTO_Source_Files": src_list or "NONE",
            "OpenQTO_Source_SHA256": source_sha256 or "NONE",
            "OpenQTO_MoM_Standard": mom_standard or "NONE",
            "OpenQTO_Unit_Scale_To_M": f"{unit_scale_to_m:g}" if unit_scale_to_m is not None else "NONE",
            "OpenQTO_Generated_UTC": gen_ts,
            "OpenQTO_License_Notice": notice,
        }
        props["OpenQTO_Provenance_Digest"] = compute_provenance_digest(props)
        return props

    def zip_comment_bytes(
        self,
        *,
        calculation_id: str = "",
        source_files: Sequence[str] = (),
    ) -> bytes:
        """Builds UTF-8 ZIP archive comment recording OpenQTO edition and license provenance."""
        src_list = ", ".join(Path(p).name for p in source_files if str(p).strip()) or "N/A"
        lines = [
            f"OpenQTO {__version__} ({__release_date__})",
            f"Author: {AUTHOR_NAME}",
            f"Copyright: {COPYRIGHT_NOTICE}",
            f"Edition: {self.status}",
            f"Licensee: {self.licensee or 'Personal / Solo Freelancer'}",
            f"License ID: {self.license_id or 'NONE'}",
            f"Calculation ID: {calculation_id or 'NONE'}",
            f"Source: {src_list}",
            f"Notice: {self.excel_footer_text(rtl=False)}",
        ]
        return ("\n".join(lines)).encode("utf-8")


_LEGACY_DIGEST_FIELDS_V1: tuple[str, ...] = (
    "OpenQTO_Version",
    "OpenQTO_Release_Date",
    "OpenQTO_Edition",
    "OpenQTO_Is_Commercial",
    "OpenQTO_Licensee",
    "OpenQTO_License_ID",
    "OpenQTO_License_Tier",
    "OpenQTO_Calculation_ID",
    "OpenQTO_Source_SHA256",
    "OpenQTO_Generated_UTC",
)

_DIGEST_FIELDS: tuple[str, ...] = (
    "OpenQTO_Version",
    "OpenQTO_Release_Date",
    "OpenQTO_Author",
    "OpenQTO_Copyright",
    "OpenQTO_Edition",
    "OpenQTO_Is_Commercial",
    "OpenQTO_Licensee",
    "OpenQTO_License_ID",
    "OpenQTO_License_Tier",
    "OpenQTO_Calculation_ID",
    "OpenQTO_Source_SHA256",
    "OpenQTO_Generated_UTC",
)


def compute_provenance_digest(
    props: dict[str, str],
    *,
    fields: Sequence[str] = _DIGEST_FIELDS,
) -> str:
    """Computes a deterministic SHA-256 provenance digest over core attribution properties."""
    canonical = {k: str(props.get(k, "")) for k in fields}
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _active_public_key_b64(public_key_b64: str | None = None) -> str:
    if public_key_b64 is not None:
        return public_key_b64.strip()
    allow_env_override = (
        "PYTEST_CURRENT_TEST" in os.environ
        or os.environ.get("OPENQTO_ALLOW_CUSTOM_PUBLIC_KEY", "").strip().lower() in {"1", "true", "yes"}
    )
    if allow_env_override:
        env_pk = os.environ.get("OPENQTO_LICENSE_PUBLIC_KEY", "").strip()
        if env_pk:
            return env_pk
    return OFFICIAL_PUBLIC_KEY_B64.strip()


def verify_license_document(
    doc: dict[str, Any],
    *,
    public_key_b64: str | None = None,
    release_date: str | None = None,
    source: str = "input",
) -> LicenseInfo:
    """Verifies a parsed license dictionary offline using Ed25519 and Perpetual Fallback rules."""
    if not isinstance(doc, dict):
        return LicenseInfo(
            status="INVALID",
            is_commercial=False,
            source=source,
            error="License payload must be a JSON object.",
        )

    pk_b64 = _active_public_key_b64(public_key_b64)
    if not pk_b64:
        return LicenseInfo(
            status="INVALID",
            is_commercial=False,
            source=source,
            error="No OpenQTO license verification public key is configured in this build.",
        )

    try:
        pub_bytes = _b64u_decode(pk_b64)
    except Exception as exc:
        return LicenseInfo(
            status="INVALID",
            is_commercial=False,
            source=source,
            error=f"Malformed public verification key: {exc}",
        )
    if len(pub_bytes) != 32 or _decode_point(pub_bytes) is None:
        return LicenseInfo(
            status="INVALID",
            is_commercial=False,
            source=source,
            error="Malformed public verification key: expected a valid 32-byte Ed25519 key.",
        )

    if doc.get("schema") != LICENSE_SCHEMA:
        return LicenseInfo(
            status="INVALID",
            is_commercial=False,
            source=source,
            error=f"Unsupported license schema: {doc.get('schema')!r}",
        )

    sig_b64 = str(doc.get("signature") or "").strip()
    licensee = str(doc.get("licensee") or "").strip()
    license_id = str(doc.get("license_id") or "").strip()
    tier = str(doc.get("tier") or "").strip().lower()
    if not sig_b64 or not licensee or not license_id:
        return LicenseInfo(
            status="INVALID",
            is_commercial=False,
            source=source,
            error="Missing required license fields (licensee, license_id, or signature).",
        )

    try:
        sig_bytes = _b64u_decode(sig_b64)
    except Exception as exc:
        return LicenseInfo(
            status="INVALID",
            is_commercial=False,
            source=source,
            error=f"Malformed license signature encoding: {exc}",
        )

    if not ed25519_verify(pub_bytes, canonical_license_bytes(doc), sig_bytes):
        return LicenseInfo(
            status="INVALID",
            is_commercial=False,
            source=source,
            error="Invalid cryptographic license signature.",
        )

    issued_at = str(doc.get("issued_at") or "").strip()
    updates_until = str(doc.get("updates_until") or "").strip()
    perpetual = bool(doc.get("perpetual_fallback", True))
    try:
        max_eng = int(doc.get("max_engineers") or 0)
    except (TypeError, ValueError):
        max_eng = 0
    rel_date_str = (release_date or __release_date__).strip()

    status = "COMMERCIAL_ACTIVE"
    err_msg = ""
    if updates_until:
        try:
            d_until = date.fromisoformat(updates_until)
            d_rel = date.fromisoformat(rel_date_str)
            if d_rel > d_until:
                if perpetual:
                    status = "COMMERCIAL_PERPETUAL_RENEWAL_NEEDED"
                else:
                    status = "INVALID"
                    err_msg = (
                        f"License expired on {updates_until} and does not include perpetual fallback."
                    )
        except ValueError:
            return LicenseInfo(
                status="INVALID",
                is_commercial=False,
                source=source,
                error=f"Invalid ISO date in updates_until ({updates_until!r}).",
            )

    return LicenseInfo(
        status=status,
        is_commercial=(status == "COMMERCIAL_ACTIVE"),
        licensee=licensee,
        tier=tier,
        license_id=license_id,
        max_engineers=max_eng,
        issued_at=issued_at,
        updates_until=updates_until,
        perpetual_fallback=perpetual,
        source=source,
        error=err_msg,
    )


def default_user_license_path() -> Path:
    """Returns the standard user-level license file path (~/.openqto/license.json)."""
    return Path.home() / ".openqto" / "license.json"


def _candidate_license_files() -> list[tuple[str, Path]]:
    candidates: list[tuple[str, Path]] = []
    env_path = os.environ.get("OPENQTO_LICENSE_PATH", "").strip()
    if env_path:
        candidates.append(("env:OPENQTO_LICENSE_PATH", Path(env_path).expanduser()))

    skill_dir = os.environ.get("OPENQTO_SKILL_DIR", "").strip()
    if skill_dir:
        candidates.append(("skill_bundle", Path(skill_dir) / DEFAULT_LICENSE_FILENAME))

    candidates.append(("cwd", Path.cwd() / DEFAULT_LICENSE_FILENAME))
    candidates.append(("user_home", default_user_license_path()))
    return candidates


def resolve_active_license(
    *,
    explicit_path: Path | None = None,
    explicit_key: str | None = None,
    public_key_b64: str | None = None,
    release_date: str | None = None,
) -> LicenseInfo:
    """Resolves and verifies the active OpenQTO license offline without ever raising."""
    if explicit_key and explicit_key.strip():
        try:
            doc = decode_license_input(explicit_key)
            return verify_license_document(
                doc,
                public_key_b64=public_key_b64,
                release_date=release_date,
                source="cli:--license-key",
            )
        except Exception as exc:
            return LicenseInfo(
                status="INVALID",
                is_commercial=False,
                source="cli:--license-key",
                error=f"Could not parse license key: {exc}",
            )

    if explicit_path is not None:
        try:
            doc = decode_license_input(explicit_path.read_text(encoding="utf-8"))
            return verify_license_document(
                doc,
                public_key_b64=public_key_b64,
                release_date=release_date,
                source=f"file:{explicit_path}",
            )
        except Exception as exc:
            return LicenseInfo(
                status="INVALID",
                is_commercial=False,
                source=f"file:{explicit_path}",
                error=f"Could not read license file: {exc}",
            )

    env_key = os.environ.get("OPENQTO_LICENSE_KEY", "").strip()
    if env_key:
        try:
            doc = decode_license_input(env_key)
            return verify_license_document(
                doc,
                public_key_b64=public_key_b64,
                release_date=release_date,
                source="env:OPENQTO_LICENSE_KEY",
            )
        except Exception as exc:
            return LicenseInfo(
                status="INVALID",
                is_commercial=False,
                source="env:OPENQTO_LICENSE_KEY",
                error=f"Could not parse OPENQTO_LICENSE_KEY: {exc}",
            )

    for src_label, cand_path in _candidate_license_files():
        try:
            if cand_path.is_file():
                doc = decode_license_input(cand_path.read_text(encoding="utf-8"))
                return verify_license_document(
                    doc,
                    public_key_b64=public_key_b64,
                    release_date=release_date,
                    source=f"{src_label}:{cand_path}",
                )
        except Exception as exc:
            return LicenseInfo(
                status="INVALID",
                is_commercial=False,
                source=f"{src_label}:{cand_path}",
                error=f"Could not read license file: {exc}",
            )

    return LicenseInfo(status="FREE_NONCOMMERCIAL_SOLO", is_commercial=False, source="none")


def activate_license(
    file_or_token: str,
    *,
    target_path: Path | None = None,
    public_key_b64: str | None = None,
) -> tuple[LicenseInfo, Path | None]:
    """Verifies a license file or token and installs it into ~/.openqto/license.json."""
    raw_in = file_or_token.strip()
    maybe_path = Path(raw_in).expanduser()
    if not raw_in.startswith(LICENSE_TOKEN_PREFIX) and maybe_path.is_file():
        raw_text = maybe_path.read_text(encoding="utf-8")
        src = f"file:{maybe_path}"
    else:
        raw_text = raw_in
        src = "token"

    try:
        doc = decode_license_input(raw_text)
    except Exception as exc:
        return (
            LicenseInfo(status="INVALID", is_commercial=False, source=src, error=f"Malformed license: {exc}"),
            None,
        )

    info = verify_license_document(doc, public_key_b64=public_key_b64, source=src)
    if info.status not in ("COMMERCIAL_ACTIVE", "COMMERCIAL_PERPETUAL_RENEWAL_NEEDED"):
        return info, None

    dest = (target_path or default_user_license_path()).expanduser()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return info, dest


# ---------------------------------------------------------------------------
# Forensic Deliverable Provenance Inspector (.xlsx, .png, .zip)
# ---------------------------------------------------------------------------

AUDIT_SHEET_NAME = "_OpenQTO_Audit"
_MAX_PNG_TEXT_DECOMPRESS_BYTES = 256 * 1024
_MAX_ZIP_MEMBER_BYTES = 16 * 1024 * 1024


def _bounded_zlib_decompress(data: bytes, max_bytes: int = _MAX_PNG_TEXT_DECOMPRESS_BYTES) -> bytes | None:
    """Decompresses a zlib stream with a strict upper bound to prevent decompression-bomb DoS."""
    try:
        decomp = zlib.decompressobj()
        out = decomp.decompress(data, max_bytes)
        if decomp.unconsumed_tail:
            return None
        rem = max_bytes - len(out)
        tail = decomp.flush(rem + 1)
        if len(out) + len(tail) > max_bytes or not decomp.eof:
            return None
        return out + tail
    except Exception:
        return None


def _safe_zip_read(
    zf: zipfile.ZipFile,
    member: str,
    max_bytes: int = _MAX_ZIP_MEMBER_BYTES,
) -> bytes | None:
    """Reads a ZIP archive member strictly capped at ``max_bytes`` uncompressed bytes."""
    try:
        zinfo = zf.getinfo(member)
        if zinfo.file_size > max_bytes:
            return None
        with zf.open(zinfo, "r") as fh:
            data = fh.read(max_bytes + 1)
        if len(data) > max_bytes:
            return None
        return data
    except Exception:
        return None


def _unescape_audit_excel_text(val: str) -> str:
    """Strips a single Excel formula-neutralizing leading apostrophe when reconciling _OpenQTO_Audit values."""
    if len(val) >= 2 and val[0] == "'" and val[1] in ("=", "+", "@", "-"):
        return val[1:]
    return val


def _read_png_text_chunks(raw: bytes) -> dict[str, str]:
    """Parses PNG tEXt, zTXt, and iTXt metadata chunks with bounded decompression using stdlib only."""
    if len(raw) < 8 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        return {}
    out: dict[str, str] = {}
    pos = 8
    n = len(raw)
    while pos + 8 <= n:
        length, ctype = struct.unpack(">I4s", raw[pos : pos + 8])
        pos += 8
        if pos + length + 4 > n:
            break
        data = raw[pos : pos + length]
        pos += length + 4  # skip CRC
        if ctype == b"tEXt":
            if len(data) > _MAX_PNG_TEXT_DECOMPRESS_BYTES:
                continue
            sep = data.find(b"\x00")
            if sep > 0:
                key = data[:sep].decode("latin-1", errors="replace")
                val = data[sep + 1 :].decode("latin-1", errors="replace")
                out[key] = val
        elif ctype == b"zTXt":
            sep = data.find(b"\x00")
            if sep > 0 and sep + 2 <= len(data):
                key = data[:sep].decode("latin-1", errors="replace")
                comp_method = data[sep + 1]
                if comp_method == 0:
                    inflated = _bounded_zlib_decompress(data[sep + 2 :], _MAX_PNG_TEXT_DECOMPRESS_BYTES)
                    if inflated is not None:
                        out[key] = inflated.decode("latin-1", errors="replace")
        elif ctype == b"iTXt":
            sep = data.find(b"\x00")
            if sep > 0 and sep + 3 <= len(data):
                key = data[:sep].decode("latin-1", errors="replace")
                comp_flag = data[sep + 1]
                comp_method = data[sep + 2]
                rest = data[sep + 3 :]
                lang_sep = rest.find(b"\x00")
                if lang_sep >= 0:
                    rest2 = rest[lang_sep + 1 :]
                    trans_sep = rest2.find(b"\x00")
                    if trans_sep >= 0:
                        txt_raw = rest2[trans_sep + 1 :]
                        if comp_flag == 1:
                            if comp_method != 0:
                                continue
                            inflated = _bounded_zlib_decompress(txt_raw, _MAX_PNG_TEXT_DECOMPRESS_BYTES)
                            if inflated is None:
                                continue
                            txt_raw = inflated
                        elif len(txt_raw) > _MAX_PNG_TEXT_DECOMPRESS_BYTES:
                            continue
                        out[key] = txt_raw.decode("utf-8", errors="replace")
        elif ctype == b"IEND":
            break
    return out


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _read_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    raw_ss = _safe_zip_read(zf, "xl/sharedStrings.xml")
    if raw_ss is None:
        return []
    try:
        root = ET.fromstring(raw_ss)
    except Exception:
        return []
    strings: list[str] = []
    for si in root:
        if _local_tag(si.tag) != "si":
            continue
        parts = [elem.text or "" for elem in si.iter() if _local_tag(elem.tag) == "t"]
        strings.append("".join(parts))
    return strings


def _extract_cell_text(cell: ET.Element, shared_strings: list[str]) -> str:
    ctype = cell.attrib.get("t", "")
    if ctype == "inlineStr":
        return "".join(e.text or "" for e in cell.iter() if _local_tag(e.tag) == "t")
    val_el = next((c for c in cell if _local_tag(c.tag) == "v"), None)
    if val_el is None or val_el.text is None:
        return ""
    if ctype == "s":
        try:
            idx = int(val_el.text)
            if 0 <= idx < len(shared_strings):
                return shared_strings[idx]
        except ValueError:
            return ""
    return val_el.text


def _corrupt_archive_report(source_name: str, file_type: str, reason: str) -> dict[str, Any]:
    return {
        "file": source_name,
        "file_type": file_type,
        "openqto_detected": False,
        "edition_status": "UNKNOWN",
        "is_commercial": False,
        "licensee": "",
        "license_id": "",
        "digest_valid": False,
        "tamper_indicators": [reason],
        "layers": {},
    }


def _inspect_xlsx_bytes(raw: bytes, *, source_name: str) -> dict[str, Any]:
    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(raw), "r")
    except (zipfile.BadZipFile, OSError, zlib.error):
        return _corrupt_archive_report(source_name, "xlsx", "Corrupt or invalid XLSX/ZIP archive.")

    with zf_ctx as zf:
        names = set(zf.namelist())
        core_props: dict[str, str] = {}
        app_props: dict[str, str] = {}
        custom_props: dict[str, str] = {}

        if "docProps/core.xml" in names:
            raw_core = _safe_zip_read(zf, "docProps/core.xml")
            if raw_core is not None:
                try:
                    root = ET.fromstring(raw_core)
                    for child in root:
                        txt = (child.text or "").strip()
                        if txt:
                            core_props[_local_tag(child.tag)] = txt
                except Exception:
                    pass

        if "docProps/app.xml" in names:
            raw_app = _safe_zip_read(zf, "docProps/app.xml")
            if raw_app is not None:
                try:
                    root = ET.fromstring(raw_app)
                    for child in root:
                        txt = (child.text or "").strip()
                        if txt:
                            app_props[_local_tag(child.tag)] = txt
                except Exception:
                    pass

        if "docProps/custom.xml" in names:
            raw_custom = _safe_zip_read(zf, "docProps/custom.xml")
            if raw_custom is not None:
                try:
                    root = ET.fromstring(raw_custom)
                    for prop in root:
                        if _local_tag(prop.tag) != "property":
                            continue
                        pname = prop.attrib.get("name", "").strip()
                        if not pname:
                            continue
                        val_txt = ""
                        for sub in prop:
                            if sub.text is not None:
                                val_txt = sub.text.strip()
                                break
                        custom_props[pname] = val_txt
                except Exception:
                    pass

        # Parse workbook.xml + rels to locate visible tabs vs veryHidden audit sheet
        wb_rels: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            raw_rels = _safe_zip_read(zf, "xl/_rels/workbook.xml.rels")
            if raw_rels is not None:
                try:
                    r_root = ET.fromstring(raw_rels)
                    for rel in r_root:
                        rid = rel.attrib.get("Id", "")
                        tgt = rel.attrib.get("Target", "")
                        if rid and tgt:
                            norm_tgt = tgt.lstrip("/")
                            if not norm_tgt.startswith("xl/"):
                                norm_tgt = f"xl/{norm_tgt}"
                            wb_rels[rid] = norm_tgt
                except Exception:
                    pass

        shared_strings = _read_shared_strings(zf)
        visible_sheet_paths: list[tuple[str, str]] = []
        audit_sheet_state = "missing"
        audit_sheet_props: dict[str, str] = {}

        if "xl/workbook.xml" in names:
            raw_wb = _safe_zip_read(zf, "xl/workbook.xml")
            if raw_wb is not None:
                try:
                    wb_root = ET.fromstring(raw_wb)
                    for sh in wb_root.iter():
                        if _local_tag(sh.tag) != "sheet":
                            continue
                        sname = sh.attrib.get("name", "")
                        sstate = sh.attrib.get("state", "visible")
                        rid = next((v for k, v in sh.attrib.items() if k.endswith("}id") or k == "id"), "")
                        spath = wb_rels.get(rid, "")
                        if sname == AUDIT_SHEET_NAME:
                            audit_sheet_state = sstate
                            if spath and spath in names:
                                raw_audit = _safe_zip_read(zf, spath)
                                if raw_audit is not None:
                                    try:
                                        a_root = ET.fromstring(raw_audit)
                                        for row_el in a_root.iter():
                                            if _local_tag(row_el.tag) != "row":
                                                continue
                                            cells = [c for c in row_el if _local_tag(c.tag) == "c"]
                                            if len(cells) >= 2:
                                                k_txt = _unescape_audit_excel_text(
                                                    _extract_cell_text(cells[0], shared_strings).strip()
                                                )
                                                v_txt = _unescape_audit_excel_text(
                                                    _extract_cell_text(cells[1], shared_strings).strip()
                                                )
                                                if k_txt and k_txt != "Property":
                                                    audit_sheet_props[k_txt] = v_txt
                                    except Exception:
                                        pass
                        elif sstate == "visible" and spath:
                            visible_sheet_paths.append((sname, spath))
                except Exception:
                    pass

        # Inspect visible sheets for screen watermark (<picture>), print watermark (<legacyDrawingHF>), and print footers
        sheets_with_bg_wm = 0
        sheets_with_hf_wm = 0
        print_footers: list[str] = []
        for _, spath in visible_sheet_paths:
            if spath not in names:
                continue
            raw_sh = _safe_zip_read(zf, spath)
            if raw_sh is None:
                continue
            try:
                s_root = ET.fromstring(raw_sh)
                has_pic = any(_local_tag(el.tag) == "picture" for el in s_root.iter())
                has_hf = any(_local_tag(el.tag) == "legacyDrawingHF" for el in s_root.iter())
                if has_pic:
                    sheets_with_bg_wm += 1
                if has_hf:
                    sheets_with_hf_wm += 1
                for el in s_root.iter():
                    if _local_tag(el.tag) == "oddFooter" and el.text:
                        ft = el.text.strip()
                        if ft and ft not in print_footers:
                            print_footers.append(ft)
            except Exception:
                pass

        primary_props = custom_props if custom_props.get("OpenQTO_Edition") else audit_sheet_props
        edition_status = primary_props.get("OpenQTO_Edition", "")
        is_comm = edition_status == "COMMERCIAL_ACTIVE"
        licensee = primary_props.get("OpenQTO_Licensee", "")
        license_id = primary_props.get("OpenQTO_License_ID", "")

        digest_valid: bool | None = None
        recorded_digest = primary_props.get("OpenQTO_Provenance_Digest")
        if recorded_digest:
            expected = compute_provenance_digest(primary_props)
            digest_valid = recorded_digest == expected
            if (
                not digest_valid
                and "OpenQTO_Author" not in primary_props
                and "OpenQTO_Copyright" not in primary_props
            ):
                legacy_expected = compute_provenance_digest(primary_props, fields=_LEGACY_DIGEST_FIELDS_V1)
                digest_valid = recorded_digest == legacy_expected

        tamper_indicators: list[str] = []
        if custom_props and audit_sheet_props:
            for key in (
                "OpenQTO_Author",
                "OpenQTO_Copyright",
                "OpenQTO_Edition",
                "OpenQTO_Licensee",
                "OpenQTO_License_ID",
                "OpenQTO_Provenance_Digest",
            ):
                if custom_props.get(key) != audit_sheet_props.get(key):
                    tamper_indicators.append(f"Mismatch between custom.xml and {AUDIT_SHEET_NAME} on '{key}'.")
        elif audit_sheet_props and not custom_props:
            tamper_indicators.append("docProps/custom.xml provenance was stripped while veryHidden audit sheet remains.")
        elif custom_props and not audit_sheet_props:
            tamper_indicators.append(f"{AUDIT_SHEET_NAME} veryHidden sheet was removed while custom.xml remains.")

        if digest_valid is False:
            tamper_indicators.append("Provenance SHA-256 digest mismatch (metadata fields were modified after generation).")

        if edition_status and not is_comm and visible_sheet_paths:
            if sheets_with_bg_wm < len(visible_sheet_paths):
                tamper_indicators.append(
                    f"Free Edition screen watermark missing on {len(visible_sheet_paths) - sheets_with_bg_wm} visible sheet(s)."
                )
            if sheets_with_hf_wm < len(visible_sheet_paths):
                tamper_indicators.append(
                    f"Free Edition print watermark missing on {len(visible_sheet_paths) - sheets_with_hf_wm} visible sheet(s)."
                )

        openqto_detected = bool(
            edition_status
            or "OpenQTO" in core_props.get("creator", "")
            or app_props.get("Application") == "OpenQTO"
            or audit_sheet_state != "missing"
        )

        return {
            "file": source_name,
            "file_type": "xlsx",
            "openqto_detected": openqto_detected,
            "edition_status": edition_status or "UNKNOWN",
            "is_commercial": is_comm,
            "licensee": licensee,
            "license_id": license_id,
            "digest_valid": digest_valid,
            "tamper_indicators": tamper_indicators,
            "layers": {
                "core_properties": core_props,
                "app_properties": app_props,
                "custom_properties": custom_props,
                "audit_sheet_state": audit_sheet_state,
                "audit_sheet_properties": audit_sheet_props,
                "visible_sheets_count": len(visible_sheet_paths),
                "sheets_with_background_watermark": sheets_with_bg_wm,
                "sheets_with_print_watermark": sheets_with_hf_wm,
                "print_footers": print_footers,
            },
        }


def inspect_deliverable_provenance(path: Path) -> dict[str, Any]:
    """Inspects embedded OpenQTO licensing and forensic provenance in any .xlsx, .png, or .zip deliverable."""
    target = Path(path).expanduser().resolve()
    if not target.is_file():
        raise FileNotFoundError(f"Deliverable file not found: {target}")

    suffix = target.suffix.lower()
    raw = target.read_bytes()

    if suffix == ".png":
        meta = _read_png_text_chunks(raw)
        edition = meta.get("OpenQTO_Edition", "")
        openqto_detected = bool(edition or meta.get("Software", "").startswith("OpenQTO"))
        return {
            "file": str(target),
            "file_type": "png",
            "openqto_detected": openqto_detected,
            "edition_status": edition or "UNKNOWN",
            "is_commercial": edition == "COMMERCIAL_ACTIVE",
            "licensee": meta.get("OpenQTO_Licensee", ""),
            "license_id": meta.get("OpenQTO_License_ID", ""),
            "digest_valid": None,
            "tamper_indicators": [],
            "layers": {
                "png_metadata": meta,
            },
        }

    if suffix == ".xlsx":
        return _inspect_xlsx_bytes(raw, source_name=str(target))

    if suffix == ".zip":
        try:
            zf_ctx = zipfile.ZipFile(io.BytesIO(raw), "r")
        except (zipfile.BadZipFile, OSError, zlib.error):
            return _corrupt_archive_report(str(target), "zip", "Corrupt or invalid ZIP archive.")

        with zf_ctx as zf:
            zip_comment = zf.comment.decode("utf-8", errors="replace").strip() if zf.comment else ""
            xlsx_entries = [n for n in zf.namelist() if n.lower().endswith(".xlsx")]
            png_entries = [n for n in zf.namelist() if n.lower().endswith(".png")]

            xlsx_report: dict[str, Any] | None = None
            if xlsx_entries:
                xlsx_raw = _safe_zip_read(zf, xlsx_entries[0])
                if xlsx_raw is not None:
                    xlsx_report = _inspect_xlsx_bytes(xlsx_raw, source_name=xlsx_entries[0])
                else:
                    xlsx_report = _corrupt_archive_report(
                        xlsx_entries[0],
                        "xlsx",
                        f"Workbook entry '{xlsx_entries[0]}' exceeds maximum safe inspection size ({_MAX_ZIP_MEMBER_BYTES} bytes).",
                    )
            png_samples: list[dict[str, Any]] = []
            png_editions: set[str] = set()
            for pname in png_entries[:10]:
                praw = _safe_zip_read(zf, pname)
                if praw is None:
                    continue
                pmeta = _read_png_text_chunks(praw)
                ped = pmeta.get("OpenQTO_Edition", "")
                if ped:
                    png_editions.add(ped)
                png_samples.append({
                    "file": pname,
                    "edition_status": ped or "UNKNOWN",
                    "licensee": pmeta.get("OpenQTO_Licensee", ""),
                    "license_id": pmeta.get("OpenQTO_License_ID", ""),
                })

            tamper_indicators: list[str] = []
            if xlsx_report:
                tamper_indicators.extend(xlsx_report.get("tamper_indicators", []))
            if not zip_comment:
                tamper_indicators.append("ZIP archive provenance comment is missing.")
            if xlsx_report and png_editions and xlsx_report["edition_status"] not in png_editions:
                tamper_indicators.append(
                    f"Edition mismatch between workbook ({xlsx_report['edition_status']}) and proof PNGs ({sorted(png_editions)})."
                )

            edition_status = (
                xlsx_report["edition_status"]
                if xlsx_report
                else (next(iter(png_editions), "UNKNOWN"))
            )
            is_comm = edition_status == "COMMERCIAL_ACTIVE"
            openqto_detected = bool(
                (xlsx_report and xlsx_report["openqto_detected"])
                or "OpenQTO" in zip_comment
                or bool(png_editions)
            )
            return {
                "file": str(target),
                "file_type": "zip",
                "openqto_detected": openqto_detected,
                "edition_status": edition_status,
                "is_commercial": is_comm,
                "licensee": xlsx_report["licensee"] if xlsx_report else (png_samples[0]["licensee"] if png_samples else ""),
                "license_id": xlsx_report["license_id"] if xlsx_report else (png_samples[0]["license_id"] if png_samples else ""),
                "digest_valid": xlsx_report["digest_valid"] if xlsx_report else None,
                "tamper_indicators": tamper_indicators,
                "layers": {
                    "zip_comment": zip_comment,
                    "workbook_report": xlsx_report,
                    "proof_png_count": len(png_entries),
                    "proof_png_samples": png_samples,
                },
            }

    raise ValueError(f"Unsupported deliverable type '{suffix}'. Expected .xlsx, .png, or .zip.")
