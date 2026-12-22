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
import json
import os
import secrets
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from . import __release_date__, __version__

LICENSE_SCHEMA = "openqto-license-v1"
LICENSE_TOKEN_PREFIX = "OPENQTO-LIC-"
DEFAULT_LICENSE_FILENAME = "openqto-license.json"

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

    status: str  # FREE_NONCOMMERCIAL_SOLO | COMMERCIAL_ACTIVE | COMMERCIAL_PERPETUAL_RENEWAL_NEEDED | INVALID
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
        """Returns the single-line Excel sheet footer text matching this license state."""
        if self.status == "COMMERCIAL_ACTIVE":
            if rtl:
                tier_lbl = TIER_LABELS_AR.get(self.tier, "تجارية")
                return f"مرخّص لـ: {self.licensee} (رخصة {tier_lbl} — رقم: {self.license_id}) | OpenQTO"
            tier_lbl = TIER_LABELS_EN.get(self.tier, "Commercial")
            return f"Licensed to: {self.licensee} ({tier_lbl} License — ID: {self.license_id}) | Generated with OpenQTO"

        if self.status == "COMMERCIAL_PERPETUAL_RENEWAL_NEEDED":
            if rtl:
                return (
                    f"مرخّص لـ: {self.licensee} (رقم: {self.license_id}) — انتهت فترة التحديثات في {self.updates_until}؛ "
                    "جدّد للإصدارات الأحدث أو استمر على النسخ المشمولة في سنتك"
                )
            return (
                f"Licensed to: {self.licensee} (ID: {self.license_id}) — Update term ended {self.updates_until}; "
                "renew for newer releases or continue using eligible earlier versions"
            )

        if rtl:
            return (
                "تم الإنشاء بواسطة OpenQTO (النسخة المجانية للاستخدام الشخصي والمستقل فقط) — "
                "استخدام المكاتب والشركات يتطلب رخصة تجارية: kareemsafwat.com"
            )
        return (
            "Generated with OpenQTO (Free Personal & Solo Freelancer Edition) — "
            "Commercial office/company use requires a license: github.com/kareem-sf/openqto/blob/main/COMMERCIAL.md"
        )

    def print_footer_text(self, *, rtl: bool = False) -> str:
        """Returns compact page footer text for Excel print / PDF export."""
        if self.status == "COMMERCIAL_ACTIVE":
            if rtl:
                return f"مرخّص لـ: {self.licensee} ({self.license_id}) — OpenQTO"
            return f"Licensed to: {self.licensee} ({self.license_id}) — OpenQTO Commercial"
        if self.status == "COMMERCIAL_PERPETUAL_RENEWAL_NEEDED":
            if rtl:
                return f"مرخّص لـ: {self.licensee} ({self.license_id}) — التحديثات منتهية في {self.updates_until}"
            return f"Licensed to: {self.licensee} ({self.license_id}) — Updates expired {self.updates_until}"
        if rtl:
            return "OpenQTO — النسخة المجانية للاستخدام الشخصي والمستقل فقط (استخدام الشركات يتطلب رخصة تجارية)"
        return "OpenQTO — Free Personal & Solo Edition (Commercial office use requires a license)"


def _active_public_key_b64(public_key_b64: str | None = None) -> str:
    if public_key_b64 is not None:
        return public_key_b64.strip()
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
    max_eng = int(doc.get("max_engineers") or 0)
    rel_date_str = (release_date or __release_date__).strip()

    status = "COMMERCIAL_ACTIVE"
    if updates_until:
        try:
            d_until = date.fromisoformat(updates_until)
            d_rel = date.fromisoformat(rel_date_str)
            if d_rel > d_until:
                status = "COMMERCIAL_PERPETUAL_RENEWAL_NEEDED"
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
