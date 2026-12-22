#!/usr/bin/env python3
"""Maintainer utility to generate Ed25519 signing keys and issue offline OpenQTO Commercial Licenses.

Usage:
  1. Generate your private signing key ONCE locally (NEVER commit this file):
       python scripts/issue_license.py keygen --out .openqto_signing_key.json
     Copy the printed OFFICIAL_PUBLIC_KEY_B64 value into openqto/licensing.py.

  2. Issue a commercial license for an engineering office or company:
       python scripts/issue_license.py issue \\
           --key .openqto_signing_key.json \\
           --org "Al-Futtaim Contracting LLC" \\
           --tier company \\
           --license-id OQTO-2026-0001 \\
           --out licenses/alfuttaim-license.json

  3. Verify an issued license offline:
       python scripts/issue_license.py verify licenses/alfuttaim-license.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from openqto.licensing import (  # noqa: E402
    _b64u_encode,
    create_signed_license,
    decode_license_input,
    ed25519_generate_keypair,
    encode_license_token,
    verify_license_document,
)


def _cmd_keygen(args: argparse.Namespace) -> int:
    out_path = Path(args.out).expanduser().resolve()
    if out_path.exists() and not args.force:
        print(f"Refusing to overwrite existing key file: {out_path} (pass --force to overwrite)", file=sys.stderr)
        return 1

    seed, pub = ed25519_generate_keypair()
    seed_b64 = _b64u_encode(seed)
    pub_b64 = _b64u_encode(pub)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {
                "algorithm": "Ed25519",
                "private_seed_b64": seed_b64,
                "public_key_b64": pub_b64,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    try:
        os.chmod(out_path, 0o600)
    except OSError:
        pass

    print(f"Saved private signing key to: {out_path} (KEEP PRIVATE — NEVER COMMIT!)")
    print("")
    print("Paste this line into openqto/licensing.py:")
    print(f'OFFICIAL_PUBLIC_KEY_B64 = "{pub_b64}"')
    return 0


def _cmd_issue(args: argparse.Namespace) -> int:
    key_path = Path(args.key).expanduser().resolve()
    key_data = json.loads(key_path.read_text(encoding="utf-8"))
    seed_b64 = str(key_data["private_seed_b64"])
    pub_b64 = str(key_data.get("public_key_b64") or "")

    lic_doc = create_signed_license(
        seed_b64,
        licensee=args.org,
        tier=args.tier,
        license_id=args.license_id,
        max_engineers=args.max_engineers,
        issued_at=args.issued_at,
        updates_until=args.updates_until,
        perpetual_fallback=not args.no_perpetual_fallback,
    )
    token = encode_license_token(lic_doc)

    # Self-verify immediately against the matching public key
    check = verify_license_document(lic_doc, public_key_b64=pub_b64 or None, source="self_check")
    if check.status not in ("COMMERCIAL_ACTIVE", "COMMERCIAL_PERPETUAL_RENEWAL_NEEDED"):
        print(f"Self-verification failed: {check.error}", file=sys.stderr)
        return 1

    if args.out:
        out_p = Path(args.out).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(lic_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"License JSON saved to: {out_p}")

    print("\n--- Signed License JSON ---")
    print(json.dumps(lic_doc, ensure_ascii=False, indent=2))
    print("\n--- Copy-Pasteable License Token ---")
    print(token)
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    raw = str(args.source).strip()
    p = Path(raw).expanduser()
    if not raw.startswith("OPENQTO-LIC-") and p.is_file():
        doc = decode_license_input(p.read_text(encoding="utf-8"))
        src = f"file:{p}"
    else:
        doc = decode_license_input(raw)
        src = "token"

    pk = args.public_key
    if args.key_file:
        kd = json.loads(Path(args.key_file).expanduser().read_text(encoding="utf-8"))
        pk = str(kd["public_key_b64"])

    info = verify_license_document(doc, public_key_b64=pk, source=src)
    print(json.dumps(info.to_public_dict(), ensure_ascii=False, indent=2))
    return 0 if info.status in ("COMMERCIAL_ACTIVE", "COMMERCIAL_PERPETUAL_RENEWAL_NEEDED") else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="OpenQTO Commercial License Issuer (Ed25519 Offline)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_kg = sub.add_parser("keygen", help="Generate a new Ed25519 keypair (keep private key offline!)")
    p_kg.add_argument("--out", default=".openqto_signing_key.json", help="Output path for private key JSON")
    p_kg.add_argument("--force", action="store_true", help="Overwrite existing key file")
    p_kg.set_defaults(func=_cmd_keygen)

    p_is = sub.add_parser("issue", help="Sign and issue a new commercial license")
    p_is.add_argument("--key", required=True, help="Path to .openqto_signing_key.json")
    p_is.add_argument("--org", required=True, help="Legal company / engineering office name")
    p_is.add_argument("--tier", choices=["small_office", "company", "enterprise"], default="small_office")
    p_is.add_argument("--license-id", required=True, help="Unique license ID (e.g. OQTO-2026-0001)")
    p_is.add_argument("--max-engineers", type=int, default=None, help="Tier engineer cap (0 = unlimited)")
    p_is.add_argument("--issued-at", default=None, help="ISO issue date YYYY-MM-DD (default: today)")
    p_is.add_argument("--updates-until", default=None, help="ISO update end date YYYY-MM-DD (default: +1 year)")
    p_is.add_argument("--no-perpetual-fallback", action="store_true", help="Disable perpetual fallback flag")
    p_is.add_argument("--out", default=None, help="Optional output path for openqto-license.json")
    p_is.set_defaults(func=_cmd_issue)

    p_vf = sub.add_parser("verify", help="Verify a signed license file or OPENQTO-LIC-... token")
    p_vf.add_argument("source", help="Path to openqto-license.json or OPENQTO-LIC-... token")
    p_vf.add_argument("--public-key", default=None, help="Override public key (base64url)")
    p_vf.add_argument("--key-file", default=None, help="Read public key from keygen JSON file")
    p_vf.set_defaults(func=_cmd_verify)

    args = ap.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
