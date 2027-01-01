"""Lightweight, privacy-preserving release check and one-command GitHub self-updater for OpenQTO.

Design principles:
- 100% offline / zero telemetry by default: passive update notices during ``openqto inspect`` are strictly
  opt-in via ``OPENQTO_CHECK_UPDATES=1`` (or run ``openqto update --check`` explicitly).
- Zero telemetry: never transmits filenames, hashes, drawings, or machine identifiers.
- Offline-safe: short socket timeout (0.75s) and local TTL caching (7 days on success, 24h on offline/error)
  in a private user-owned cache directory (0o700 on POSIX).
- Opt-out override: set ``OPENQTO_NO_UPDATE_CHECK=1`` to suppress passive checks even when opted in.
"""

from __future__ import annotations

import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

from . import __version__

GITHUB_REPO = "kareem-sf/openqto"
LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"
SKILL_ZIP_DOWNLOAD_URL = f"https://github.com/{GITHUB_REPO}/releases/latest/download/openqto-skill.zip"
MAIN_ARCHIVE_URL = f"https://github.com/{GITHUB_REPO}/archive/refs/heads/main.zip"

CHECK_TTL_SECONDS = 7 * 24 * 3600
ERROR_TTL_SECONDS = 24 * 3600
PASSIVE_TIMEOUT_SECONDS = 0.75
ACTIVE_TIMEOUT_SECONDS = 5.0

_SEMVER_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?$")


def parse_version_tuple(raw: str) -> tuple[int, int, int] | None:
    """Parse a clean release tag like ``v0.0.2`` or ``0.1.0`` into ``(major, minor, patch)``.

    Pre-release suffixes (e.g. ``-rc1``, ``-beta``) intentionally return ``None`` so unstable tags
    are never advertised to engineers.
    """
    m = _SEMVER_RE.match(raw.strip())
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    return (major, minor, patch)


def is_newer_version(latest: str, current: str = __version__) -> bool:
    latest_t = parse_version_tuple(latest)
    current_t = parse_version_tuple(current)
    if latest_t is None or current_t is None:
        return False
    return latest_t > current_t


def is_bundled_skill_runtime() -> bool:
    """Return True when running from the offline ``openqto-skill.zip`` vendor bundle."""
    if os.environ.get("OPENQTO_BUNDLED_SKILL", "").strip() == "1":
        return True
    resolved_str = str(Path(__file__).resolve()).replace("\\", "/")
    return "openqto_vendor_" in resolved_str or "/.cache/openqto/vendor_" in resolved_str


def _ensure_private_parent(parent: Path) -> bool:
    """Ensures ``parent`` is a non-symlink directory owned by the current UID with 0o700 permissions on POSIX."""
    try:
        if parent.is_symlink():
            return False
        if parent.exists():
            if not parent.is_dir():
                return False
            if hasattr(os, "getuid"):
                if parent.lstat().st_uid != os.getuid():
                    return False
                try:
                    os.chmod(parent, 0o700)
                except OSError:
                    pass
            return os.access(parent, os.W_OK)
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if parent.is_symlink():
            return False
        if hasattr(os, "getuid"):
            if parent.lstat().st_uid != os.getuid():
                return False
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        return os.access(parent, os.W_OK)
    except OSError:
        return False


def _get_cache_path() -> Path:
    override = os.environ.get("OPENQTO_UPDATE_CACHE_PATH", "").strip()
    if override:
        return Path(override)

    candidates: list[Path] = []
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            candidates.append(Path(local_app_data) / "openqto" / "update_check.json")
    try:
        candidates.append(Path.home() / ".cache" / "openqto" / "update_check.json")
    except Exception:
        pass
    if hasattr(os, "getuid"):
        candidates.append(
            Path(tempfile.gettempdir()) / f"openqto_cache_{os.getuid()}" / "update_check.json"
        )
    else:
        candidates.append(Path(tempfile.gettempdir()) / "openqto_cache" / "update_check.json")

    for path in candidates:
        if _ensure_private_parent(path.parent) and not path.is_symlink():
            return path
    uid_tag = str(os.getuid()) if hasattr(os, "getuid") else "user"
    return Path(tempfile.mkdtemp(prefix=f"openqto_update_{uid_tag}_")) / "update_check.json"


def _read_cache(cache_path: Path) -> dict[str, Any] | None:
    try:
        if not cache_path.exists() or cache_path.is_symlink():
            return None
        if hasattr(os, "getuid") and cache_path.lstat().st_uid != os.getuid():
            return None
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_cache(cache_path: Path, payload: dict[str, Any]) -> None:
    try:
        if cache_path.is_symlink():
            return
        cache_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if cache_path.parent.is_symlink():
            return
        if hasattr(os, "getuid") and cache_path.parent.lstat().st_uid != os.getuid():
            return
        cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        if hasattr(os, "getuid"):
            try:
                os.chmod(cache_path, 0o600)
            except OSError:
                pass
    except Exception:
        pass


def _clear_cache() -> None:
    try:
        cache_path = _get_cache_path()
        if cache_path.exists():
            cache_path.unlink()
    except Exception:
        pass


def _fetch_latest_release(timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(
        LATEST_RELEASE_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"openqto/{__version__}",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(body)
    if not isinstance(parsed, dict):
        raise ValueError("Unexpected GitHub release payload")
    tag_name = str(parsed.get("tag_name") or "").strip()
    clean_ver = tag_name.lstrip("vV")
    html_url = str(parsed.get("html_url") or RELEASES_PAGE_URL).strip()
    return {
        "ok": True,
        "tag_name": tag_name,
        "latest_version": clean_ver,
        "release_url": html_url,
    }


def _build_notice_dict(latest_version: str, release_url: str, bundled: bool) -> dict[str, Any]:
    if bundled:
        msg = (
            f"A newer OpenQTO release (v{latest_version}) is available (current: v{__version__}). "
            f"Download the updated openqto-skill.zip from {SKILL_ZIP_DOWNLOAD_URL} and replace it in your AI app's Skills tab."
        )
    else:
        msg = (
            f"A newer OpenQTO release (v{latest_version}) is available (current: v{__version__}). "
            "Ask your AI assistant to update OpenQTO or run `openqto update`."
        )
    return {
        "current_version": __version__,
        "latest_version": latest_version,
        "release_url": release_url,
        "skill_zip_url": SKILL_ZIP_DOWNLOAD_URL,
        "bundled_skill": bundled,
        "message": msg,
    }


def check_for_updates(
    *,
    timeout: float = PASSIVE_TIMEOUT_SECONDS,
    use_cache: bool = True,
    now: float | None = None,
) -> dict[str, Any]:
    """Check GitHub Releases for a newer OpenQTO version. Never raises on network or filesystem errors."""
    ts = time.time() if now is None else now
    bundled = is_bundled_skill_runtime()
    cache_path = _get_cache_path()

    if use_cache:
        cached = _read_cache(cache_path)
        if cached is not None:
            checked_at: float | None
            try:
                raw_ts = cached.get("checked_at")
                checked_at = float(raw_ts) if raw_ts is not None else 0.0
                if not math.isfinite(checked_at):
                    checked_at = None
            except (TypeError, ValueError):
                checked_at = None
            was_ok = bool(cached.get("ok"))
            ttl = CHECK_TTL_SECONDS if was_ok else ERROR_TTL_SECONDS
            if checked_at is not None and 0.0 <= (ts - checked_at) < ttl:
                if not was_ok:
                    return {
                        "reachable": False,
                        "cached": True,
                        "current_version": __version__,
                        "latest_version": None,
                        "update_available": False,
                        "bundled_skill": bundled,
                    }
                latest_ver = str(cached.get("latest_version") or "")
                rel_url = str(cached.get("release_url") or RELEASES_PAGE_URL)
                tag_name = str(cached.get("tag_name") or f"v{latest_ver}")
                newer = is_newer_version(latest_ver, __version__)
                res: dict[str, Any] = {
                    "reachable": True,
                    "cached": True,
                    "current_version": __version__,
                    "latest_version": latest_ver,
                    "tag_name": tag_name,
                    "release_url": rel_url,
                    "update_available": newer,
                    "bundled_skill": bundled,
                }
                if newer:
                    res["notice"] = _build_notice_dict(latest_ver, rel_url, bundled)
                return res

    try:
        fetched = _fetch_latest_release(timeout=timeout)
        latest_ver = fetched["latest_version"]
        rel_url = fetched["release_url"]
        tag_name = fetched["tag_name"]
        _write_cache(
            cache_path,
            {
                "checked_at": ts,
                "ok": True,
                "tag_name": tag_name,
                "latest_version": latest_ver,
                "release_url": rel_url,
            },
        )
        newer = is_newer_version(latest_ver, __version__)
        out: dict[str, Any] = {
            "reachable": True,
            "cached": False,
            "current_version": __version__,
            "latest_version": latest_ver,
            "tag_name": tag_name,
            "release_url": rel_url,
            "update_available": newer,
            "bundled_skill": bundled,
        }
        if newer:
            out["notice"] = _build_notice_dict(latest_ver, rel_url, bundled)
        return out
    except Exception:
        _write_cache(cache_path, {"checked_at": ts, "ok": False})
        return {
            "reachable": False,
            "cached": False,
            "current_version": __version__,
            "latest_version": None,
            "update_available": False,
            "bundled_skill": bundled,
        }


def maybe_get_update_notice() -> dict[str, Any] | None:
    """Strictly opt-in passive, non-blocking update check used by ``openqto inspect -o ...``.

    Disabled by default to guarantee 100% offline / zero-telemetry operation.
    Set ``OPENQTO_CHECK_UPDATES=1`` to enable passive release checks, or run
    ``openqto update --check`` explicitly. Setting ``OPENQTO_NO_UPDATE_CHECK=1``
    always suppresses passive checks.
    """
    if os.environ.get("OPENQTO_NO_UPDATE_CHECK", "").strip().lower() in {"1", "true", "yes"}:
        return None
    explicit_opt_in = os.environ.get("OPENQTO_CHECK_UPDATES", "").strip().lower() in {"1", "true", "yes"}
    test_opt_in = (
        "PYTEST_CURRENT_TEST" in os.environ
        and os.environ.get("OPENQTO_ENABLE_UPDATE_CHECK_IN_TESTS", "").strip() == "1"
    )
    if not (explicit_opt_in or test_opt_in):
        return None

    info = check_for_updates(timeout=PASSIVE_TIMEOUT_SECONDS, use_cache=True)
    notice = info.get("notice")
    return notice if isinstance(notice, dict) else None


def _pip_install_archive(archive_url: str, *, with_bim: bool, force_reinstall_pkg: bool) -> subprocess.CompletedProcess[str]:
    spec = f"openqto[bim] @ {archive_url}" if with_bim else archive_url
    cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--no-cache-dir", spec]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return proc
    if force_reinstall_pkg:
        refresh_cmd = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--upgrade",
            "--force-reinstall",
            "--no-deps",
            "--no-cache-dir",
            archive_url,
        ]
        return subprocess.run(refresh_cmd, capture_output=True, text=True, check=False)
    return proc


def _probe_installed_version() -> str:
    proc = subprocess.run(
        [sys.executable, "-c", "import openqto; print(openqto.__version__)"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return __version__


def run_self_update(*, check_only: bool = False, force: bool = False) -> tuple[int, dict[str, Any]]:
    """Check for updates or upgrade OpenQTO in-place directly from GitHub without requiring ``git`` or PyPI."""
    info = check_for_updates(timeout=ACTIVE_TIMEOUT_SECONDS, use_cache=False)
    bundled = bool(info.get("bundled_skill"))
    latest_ver = info.get("latest_version")
    update_available = bool(info.get("update_available"))
    release_url = str(info.get("release_url") or RELEASES_PAGE_URL)

    if check_only:
        if not info.get("reachable"):
            msg = (
                f"Running OpenQTO v{__version__}. GitHub Releases could not be reached right now "
                "(offline or sandboxed environment)."
            )
        elif update_available and isinstance(info.get("notice"), dict):
            msg = str(info["notice"]["message"])
        else:
            msg = f"OpenQTO v{__version__} is up to date."
        return 0, {
            "status": "OK",
            "current_version": __version__,
            "latest_version": latest_ver,
            "update_available": update_available,
            "reachable": bool(info.get("reachable")),
            "bundled_skill": bundled,
            "release_url": release_url,
            "skill_zip_url": SKILL_ZIP_DOWNLOAD_URL,
            "message": msg,
        }

    if bundled:
        return 0, {
            "status": "BUNDLED_SKILL_MANUAL_UPDATE",
            "current_version": __version__,
            "latest_version": latest_ver,
            "update_available": update_available,
            "skill_zip_url": SKILL_ZIP_DOWNLOAD_URL,
            "release_url": release_url,
            "message": (
                "You are using the offline OpenQTO Skill archive (openqto-skill.zip) inside ChatGPT, Claude, or Gemini. "
                f"To update, download the latest archive from {SKILL_ZIP_DOWNLOAD_URL} and replace it in your AI app's Skills tab."
            ),
        }

    if info.get("reachable") and not update_available and not force:
        return 0, {
            "status": "UP_TO_DATE",
            "current_version": __version__,
            "latest_version": latest_ver or __version__,
            "release_url": release_url,
            "message": f"OpenQTO v{__version__} is already on the latest release. Use `openqto update --force` to reinstall from GitHub main.",
        }

    tag_name = str(info.get("tag_name") or "").strip()
    if update_available and tag_name and not force:
        archive_url = f"https://github.com/{GITHUB_REPO}/archive/refs/tags/{tag_name}.zip"
    else:
        archive_url = MAIN_ARCHIVE_URL

    want_bim = importlib.util.find_spec("ifcopenshell") is not None
    bim_installed = False
    if want_bim:
        proc = _pip_install_archive(archive_url, with_bim=True, force_reinstall_pkg=force)
        if proc.returncode == 0:
            bim_installed = True
        else:
            proc = _pip_install_archive(archive_url, with_bim=False, force_reinstall_pkg=force)
    else:
        # Try upgrading with [bim] first in case a wheel is available; gracefully fall back to core
        proc = _pip_install_archive(archive_url, with_bim=True, force_reinstall_pkg=force)
        if proc.returncode == 0:
            bim_installed = True
        else:
            proc = _pip_install_archive(archive_url, with_bim=False, force_reinstall_pkg=force)

    if proc.returncode != 0:
        err_tail = (proc.stderr or proc.stdout or "pip upgrade failed").strip()[-600:]
        return 1, {
            "status": "ERROR",
            "current_version": __version__,
            "source": archive_url,
            "message": f"Failed to update OpenQTO from {archive_url}: {err_tail}",
        }

    _clear_cache()
    installed_ver = _probe_installed_version()
    return 0, {
        "status": "UPDATED",
        "previous_version": __version__,
        "installed_version": installed_ver,
        "source": archive_url,
        "bim_enabled": bim_installed,
        "release_url": release_url,
        "message": f"OpenQTO has been updated to v{installed_ver}.",
    }
