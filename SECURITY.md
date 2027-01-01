# Security Policy

## Local & Offline-First Architecture (Zero Telemetry Default)

`OpenQTO` calculates CAD (`DWG`/`DXF`), BIM (`IFC`), and vector/raster `PDF` quantities deterministically inside your own AI session or local workstation.

- **Zero Telemetry & Offline Default:** `openqto inspect`, `disambiguate`, `validate`, `calculate`, and `license` make zero outbound network calls by default and never upload drawings, schedules, or workbooks to third-party servers.
- **Opt-In Update Checks:** Passive release checks during `openqto inspect -o` are disabled by default. Set `OPENQTO_CHECK_UPDATES=1` to opt in, or run `openqto update --check` / `openqto update` explicitly. Set `OPENQTO_NO_UPDATE_CHECK=1` to suppress passive checks even if opted in.

## Hardening Controls

- **Private UID-Scoped Caches (`0o700`):** Local DWG conversion caches, offline skill vendor unpack directories, and update-check metadata are stored in user-owned private directories (`0o700` on POSIX) with symlink and UID ownership verification.
- **Zero-Pickle Policy:** OpenQTO does not deserialize untrusted `pickle` payloads from temporary or shared cache directories.
- **Trusted Executable Discovery:** Node.js/WASM DWG helper discovery is confined to package-internal paths or explicit opt-in environment variables (`OPENQTO_CADKIT_RUNNER` / `OPENQTO_DWG_WASM_RUNNER`); untrusted working directories and shared temp paths are never searched. External archive extraction validates every member path against Zip Slip and symlink escapes.
- **Proof Path & Archive Confinement:** HTML proof embedding (`_resolve_proof_path`) and deliverable ZIP packaging (`package_qto_deliverable_zip`) reject symlinks and any path resolving outside `proofs_dir`. Forensic provenance inspection (`openqto license inspect`) enforces strict decompression and ZIP member size limits against decompression bombs.
- **Output Surface Injection Defenses:** Untrusted CAD/BIM/PDF text is neutralized against Excel formula injection (`=`, `+`, `-`, `@`), `SUMIFS`/`COUNTIFS` operator/wildcard injection (`<`, `>`, `=`, `*`, `?`, `~`), worksheet title/hyperlink injection, HTML/JSON XSS breakouts, and Unicode bidi override spoofing.

## Supported Versions

| Version | Supported |
| :--- | :--- |
| `0.0.x` | Yes |

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories on [`kareem-sf/openqto`](https://github.com/kareem-sf/openqto/security/advisories/new).
