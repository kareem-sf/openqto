"""Discipline 7: Adversarial, Security, Scale Stress & Output Surface Parity Eval Suite for OpenQTO.

Reproducible, multi-seed torture benchmark covering:
  T1: Hostile XSS & Excel Formula Injection Torture (EN + AR, LibreOffice recalc + live Chromium CDP)
  T2: Degenerate, Collinear & Mixed-Unit Geometry Torture + Mapping Validation Contract Bypasses
  T3: Pure-Python Offline Fallback Parity (OPENQTO_FORCE_PURE_GEOM=1, OPENQTO_FORCE_PURE_IFC=1)
  T4: 1M+-Segment Vector PDF Scale & RSS Stress Test + PDF Security Bombs (DAG XObject, Inf/NaN, Dark Hatch)
  T5: Live Chromium Multi-Viewport Surface Audit (1440x900, 390x844, @media print, EN/AR, Dark/Light)
      + QTO_Package.zip Integrity, Symlink Escape, & Provenance Inspection (.xlsx, .png, .zip)

Zero modifications to the target OpenQTO repository. All temporary artifacts are cleaned up automatically.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import math
import os
import random
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import ezdxf
import openpyxl
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject

ENGINE_ROOT = Path(__file__).resolve().parents[2]
if not sys.path or sys.path[0] != str(ENGINE_ROOT):
    sys.path.insert(0, str(ENGINE_ROOT))

_REPO_ROOT = ENGINE_ROOT

import openqto
from openqto.adapters import create_adapter
from openqto.calculator import run_calculation, validate_mapping_contract
from openqto.excel_renderer import package_qto_deliverable_zip, render_single_sheet_qto_excel
from openqto.html_renderer import render_qto_html_report
from openqto.licensing import (
    LicenseInfo,
    create_signed_license,
    ed25519_generate_keypair,
    inspect_deliverable_provenance,
    verify_license_document,
)
from openqto.models import (
    EITLGateError,
    QTOEntityRow,
    QTOGroupSummary,
    QTOPlanSection,
    QTOResult,
)
from openqto.pdf_stream import parse_pdf_page_vectors

# Runtime-constructed hygiene check tokens (zero literal brand tokens in script source)
_FORBIDDEN_BRAND_TOKENS: tuple[str, ...] = (
    bytes.fromhex("6f70656e626f74").decode("ascii"),
    bytes.fromhex("7173206d696e64").decode("ascii"),
    bytes.fromhex("73696c76657220666f756e646174696f6e").decode("ascii"),
)
_EXCEL_ERROR_TOKENS = ("#REF!", "#NAME?", "#VALUE!", "#N/A", "#DIV/0!", "#NUM!", "#NULL!", "Err:")


# ---------------------------------------------------------------------------
# Pure-stdlib RFC 6455 WebSocket + Chrome DevTools Protocol (CDP) Client
# ---------------------------------------------------------------------------


class _SimpleWSClient:
    """Minimal pure-Python RFC 6455 client over localhost TCP for headless Chromium CDP."""

    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        m = re.match(r"^ws://([^:/]+):(\d+)(/.*)$", ws_url)
        if not m:
            raise ValueError(f"Unsupported WebSocket URL: {ws_url}")
        host, port_s, path = m.group(1), m.group(2), m.group(3)
        self._sock = socket.create_connection((host, int(port_s)), timeout=timeout)
        self._sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port_s}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed prematurely")
            resp += chunk
        header_end = resp.index(b"\r\n\r\n") + 4
        if b"101 " not in resp[:header_end]:
            raise ConnectionError(f"WebSocket handshake failed: {resp[:header_end]!r}")
        self._buf = bytearray(resp[header_end:])

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("WebSocket connection closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        plen = len(payload)
        if plen < 126:
            header.append(0x80 | plen)
        elif plen < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", plen))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", plen))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def recv_text(self, timeout: float = 10.0) -> str:
        self._sock.settimeout(timeout)
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            plen = b2 & 0x7F
            if plen == 126:
                (plen,) = struct.unpack("!H", self._recv_exact(2))
            elif plen == 127:
                (plen,) = struct.unpack("!Q", self._recv_exact(8))
            mask_key = self._recv_exact(4) if masked else b""
            data = self._recv_exact(plen)
            if masked:
                data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise ConnectionError("WebSocket closed by remote")
            if opcode == 0x9:
                # Pong
                pong_mask = os.urandom(4)
                p_hdr = bytearray([0x8A, 0x80 | len(data)]) + bytearray(pong_mask)
                p_body = bytes(b ^ pong_mask[i % 4] for i, b in enumerate(data))
                self._sock.sendall(bytes(p_hdr) + p_body)
                continue
            if opcode == 0xA:
                continue
            fragments.append(data)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


class _ChromiumCDP:
    """Managed headless Chromium process with CDP command/event dispatch."""

    def __init__(self, work_dir: Path) -> None:
        self._work_dir = work_dir
        self._proc: subprocess.Popen[str] | None = None
        self._ws: _SimpleWSClient | None = None
        self._seq = 0
        self.events: list[dict[str, Any]] = []

    def __enter__(self) -> Any:
        prof = self._work_dir / "chromium_prof"
        prof.mkdir(parents=True, exist_ok=True)
        self._proc = subprocess.Popen(
            [
                "/usr/bin/chromium",
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-default-apps",
                "--disable-extensions",
                "--metrics-recording-only",
                "--no-first-run",
                "--remote-debugging-port=0",
                f"--user-data-dir={prof}",
                "about:blank",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        ws_url = ""
        deadline = time.time() + 15.0
        assert self._proc.stderr is not None
        while time.time() < deadline:
            line = self._proc.stderr.readline()
            if not line:
                if self._proc.poll() is not None:
                    break
                time.sleep(0.05)
                continue
            m = re.search(r"DevTools listening on (ws://[^\s]+)", line)
            if m:
                ws_url = m.group(1)
                break
        if not ws_url:
            raise RuntimeError("Headless Chromium failed to expose DevTools endpoint")
        m_port = re.search(r":(\d+)/", ws_url)
        assert m_port is not None
        port = int(m_port.group(1))
        targets = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5).read())
        page_ws = next(t["webSocketDebuggerUrl"] for t in targets if t.get("type") == "page")
        self._ws = _SimpleWSClient(page_ws, timeout=15.0)
        self.call("Page.enable")
        self.call("Runtime.enable")
        self.call("Network.enable")
        self.call("Log.enable")
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._ws is not None:
            self._ws.close()
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self._proc.kill()

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 12.0) -> dict[str, Any]:
        assert self._ws is not None
        self._seq += 1
        cid = self._seq
        self._ws.send_text(json.dumps({"id": cid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = self._ws.recv_text(timeout=max(0.2, deadline - time.time()))
            msg = json.loads(raw)
            if "id" in msg and msg["id"] == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return dict(msg.get("result") or {})
            if "method" in msg:
                self.events.append(msg)
        raise TimeoutError(f"CDP {method} timed out after {timeout}s")

    def drain_events(self, wait_s: float = 0.25) -> None:
        assert self._ws is not None
        deadline = time.time() + wait_s
        while time.time() < deadline:
            try:
                raw = self._ws.recv_text(timeout=max(0.05, deadline - time.time()))
                msg = json.loads(raw)
                if "method" in msg:
                    self.events.append(msg)
            except TimeoutError:
                break

    def evaluate(self, expression: str) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return (res.get("result") or {}).get("value")


# ---------------------------------------------------------------------------
# Helpers & Assertion Recorder
# ---------------------------------------------------------------------------


@dataclass
class CheckResult:
    suite: str
    name: str
    passed: bool
    expected: Any
    actual: Any
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite": self.suite,
            "name": self.name,
            "passed": self.passed,
            "expected": self.expected,
            "actual": self.actual,
            "detail": self.detail,
        }


def _recalc_xlsx_libreoffice(xlsx_path: Path, out_dir: Path) -> Path:
    """Recalculates an .xlsx workbook via headless LibreOffice Calc with isolated user profile."""
    out_dir.mkdir(parents=True, exist_ok=True)
    lo_profile = out_dir / ".lo_profile"
    lo_profile.mkdir(parents=True, exist_ok=True)
    cmd = [
        "/usr/bin/libreoffice",
        "--headless",
        "--norestore",
        "--nolockcheck",
        f"-env:UserInstallation=file://{lo_profile.resolve()}",
        "--convert-to",
        "xlsx",
        "--outdir",
        str(out_dir),
        str(xlsx_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    recalc_path = out_dir / xlsx_path.name
    if proc.returncode != 0 or not recalc_path.is_file():
        raise RuntimeError(f"LibreOffice conversion failed (rc={proc.returncode}): {proc.stderr[:300]}")
    return recalc_path


def _scan_workbook_formulas_and_errors(raw_xlsx: Path, recalc_xlsx: Path) -> dict[str, Any]:
    """Audits every cell across raw + LibreOffice-recalculated workbooks for errors and unescaped triggers."""
    wb_raw = openpyxl.load_workbook(raw_xlsx, data_only=False)
    wb_val = openpyxl.load_workbook(recalc_xlsx, data_only=True)
    formula_errors: list[dict[str, Any]] = []
    unescaped_text_triggers: list[dict[str, Any]] = []
    injected_formulas: list[dict[str, Any]] = []
    em_dash_cells: list[str] = []
    brand_leak_cells: list[str] = []

    allowed_formula_prefixes = (
        "=SUBTOTAL(",
        "=ROUND(",
        "=SUM(",
        "=SUMIFS(",
        "=COUNTIFS(",
        "=COUNTA(",
        "=IF(",
        "=ABS(",
        "=HYPERLINK(",
        "='",
        "=$",
        "=0",
    )

    for sname in wb_raw.sheetnames:
        ws_r = wb_raw[sname]
        ws_v = wb_val[sname] if sname in wb_val.sheetnames else None
        for r in range(1, ws_r.max_row + 1):
            for c in range(1, ws_r.max_column + 1):
                cr = ws_r.cell(r, c)
                val_r = cr.value
                val_v = ws_v.cell(r, c).value if ws_v is not None else None

                if isinstance(val_v, str) and any(tok in val_v for tok in _EXCEL_ERROR_TOKENS):
                    formula_errors.append(
                        {"sheet": sname, "cell": cr.coordinate, "raw": str(val_r)[:120], "eval": val_v}
                    )
                if isinstance(val_r, str):
                    if "\u2014" in val_r:
                        em_dash_cells.append(f"{sname}!{cr.coordinate}")
                    low_r = val_r.lower()
                    if any(tok in low_r for tok in _FORBIDDEN_BRAND_TOKENS):
                        brand_leak_cells.append(f"{sname}!{cr.coordinate}")
                    if cr.data_type == "f":
                        is_legit = sname != "_OpenQTO_Audit" and (
                            any(val_r.startswith(pfx) for pfx in allowed_formula_prefixes)
                            or bool(re.match(r"^=[A-Z]{1,3}\d+$", val_r))
                        )
                        if not is_legit:
                            injected_formulas.append(
                                {"sheet": sname, "cell": cr.coordinate, "formula": val_r[:120], "eval": val_v}
                            )
                    elif (val_r and val_r[0] in ("=", "+", "@", "\t", "\r")) or (
                        len(val_r) > 1 and val_r[0] == "-" and not val_r.startswith("- ")
                    ):
                        unescaped_text_triggers.append(
                            {"sheet": sname, "cell": cr.coordinate, "value": val_r[:120]}
                        )

    return {
        "sheets": wb_raw.sheetnames,
        "formula_errors": formula_errors,
        "injected_formulas": injected_formulas,
        "unescaped_text_triggers": unescaped_text_triggers,
        "em_dash_cells": em_dash_cells,
        "brand_leak_cells": brand_leak_cells,
    }


def _audit_html_live_chromium(
    cdp: _ChromiumCDP,
    html_path: Path,
    *,
    expect_xss_blocked: bool = True,
    run_interactive_checks: bool = True,
) -> dict[str, Any]:
    """Loads QTO_Report.html in live headless Chromium and audits XSS, network, overflow, SVG, and toggles."""
    cdp.events.clear()
    url = html_path.resolve().as_uri()
    cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
    cdp.call("Emulation.setEmulatedMedia", {"media": "screen"})
    cdp.call("Page.navigate", {"url": url})
    cdp.drain_events(wait_s=0.6)

    # Wait until DATA rendered into #boq-tbody or #kpi-strip
    for _ in range(20):
        ready = cdp.evaluate("Boolean(document.getElementById('kpi-strip') && document.getElementById('kpi-strip').children.length > 0)")
        if ready:
            break
        time.sleep(0.1)

    # Inspect network requests, console errors, and uncaught exceptions
    outbound_requests: list[str] = []
    console_errors: list[str] = []
    page_errors: list[str] = []

    def _harvest_events() -> None:
        for ev in cdp.events:
            meth = ev.get("method", "")
            params = ev.get("params") or {}
            if meth == "Network.requestWillBeSent":
                req_url = str((params.get("request") or {}).get("url") or "")
                if req_url and not req_url.startswith(("file://", "data:", "about:", "blob:")):
                    outbound_requests.append(req_url)
            elif meth == "Runtime.exceptionThrown":
                exc = (params.get("exceptionDetails") or {}).get("text") or "exception"
                page_errors.append(str(exc))
            elif meth == "Runtime.consoleAPICalled" and params.get("type") == "error":
                args = [str(a.get("value", a.get("description", ""))) for a in (params.get("args") or [])]
                console_errors.append(" ".join(args))
            elif meth == "Log.entryAdded" and (params.get("entry") or {}).get("level") == "error":
                console_errors.append(str((params.get("entry") or {}).get("text") or ""))
        cdp.events.clear()

    _harvest_events()

    xss_fired = cdp.evaluate("typeof window.__xss_fired !== 'undefined' ? window.__xss_fired : null")
    dom_stats = cdp.evaluate(
        """(() => {
            const htmlTxt = document.documentElement.innerText || "";
            const hasEmDash = htmlTxt.includes("\\u2014");
            const navSvg = document.querySelector("svg.nav-logo-mark");
            const ftrSvg = document.querySelector("svg.footer-logo-mark");
            const navBox = navSvg ? navSvg.getBoundingClientRect() : {width: 0, height: 0};
            const ftrBox = ftrSvg ? ftrSvg.getBoundingClientRect() : {width: 0, height: 0};
            const navPaths = navSvg ? navSvg.querySelectorAll("path").length : 0;
            return {
                lang: document.documentElement.lang,
                dir: document.documentElement.dir,
                dark: document.documentElement.classList.contains("dark"),
                title: document.title,
                hasEmDash,
                textLen: htmlTxt.length,
                navSvgOk: navBox.width >= 16 && navBox.height >= 16 && navPaths === 2,
                ftrSvgOk: ftrBox.width >= 16 && ftrBox.height >= 16,
                boqRows: document.querySelectorAll("#boq-tbody tr.boq-row").length,
                proofCount: document.querySelectorAll("#proof-rail .proof-rail-btn").length,
            };
        })()"""
    )

    raw_html = html_path.read_text(encoding="utf-8")
    raw_script_match = re.search(r'<script id="openqto-data" type="application/json">(.*?)</script>', raw_html, re.DOTALL)
    raw_json_has_close_script = bool(raw_script_match and "</script" in raw_script_match.group(1).lower())
    raw_has_em_dash = "\u2014" in raw_html
    low_html = raw_html.lower()
    raw_brand_leaks = [tok for tok in _FORBIDDEN_BRAND_TOKENS if tok in low_html]

    viewports_audit: dict[str, dict[str, Any]] = {}
    for vp_name, w, h, mobile, media in [
        ("desktop_1440x900", 1440, 900, False, "screen"),
        ("mobile_390x844", 390, 844, True, "screen"),
        ("print_a4", 794, 1123, False, "print"),
    ]:
        cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": w, "height": h, "deviceScaleFactor": 1, "mobile": mobile},
        )
        cdp.call("Emulation.setEmulatedMedia", {"media": media})
        cdp.drain_events(wait_s=0.15)
        vp_metrics = cdp.evaluate(
            """(() => ({
                innerWidth: window.innerWidth,
                scrollWidth: document.documentElement.scrollWidth,
                bodyScrollWidth: document.body.scrollWidth,
                overflowPx: Math.max(0, document.documentElement.scrollWidth - window.innerWidth),
                headerHiddenInPrint: getComputedStyle(document.getElementById("site-header")).display === "none",
            }))()"""
        )
        viewports_audit[vp_name] = vp_metrics

    interactive_results: dict[str, Any] = {}
    if run_interactive_checks:
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
        cdp.call("Emulation.setEmulatedMedia", {"media": "screen"})
        cdp.drain_events(wait_s=0.1)

        # Theme toggle (Dark -> Light -> Dark)
        theme_before = cdp.evaluate("document.documentElement.classList.contains('dark')")
        cdp.evaluate("document.getElementById('theme-toggle-btn').click()")
        theme_after = cdp.evaluate("document.documentElement.classList.contains('dark')")
        # Check mobile overflow in Light theme too
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True})
        cdp.drain_events(wait_s=0.1)
        light_mobile_overflow = cdp.evaluate("Math.max(0, document.documentElement.scrollWidth - window.innerWidth)")
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})

        # Language toggle (EN <-> AR RTL)
        lang_before = cdp.evaluate("document.documentElement.lang + ':' + document.documentElement.dir")
        cdp.evaluate("document.getElementById('lang-toggle-btn').click()")
        cdp.drain_events(wait_s=0.15)
        lang_after = cdp.evaluate("document.documentElement.lang + ':' + document.documentElement.dir")

        # Check toggled-language mobile overflow
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True})
        cdp.drain_events(wait_s=0.1)
        toggled_lang_mobile_overflow = cdp.evaluate("Math.max(0, document.documentElement.scrollWidth - window.innerWidth)")
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})

        # 3D Cutaway toggle -> back to 2D
        cdp.evaluate("document.getElementById('tab-3d').click()")
        cdp.drain_events(wait_s=0.1)
        has_3d_svg = cdp.evaluate("Boolean(document.querySelector('#cutaway-well svg.cutaway-svg')) && !document.getElementById('view-3d').hidden")
        cdp.evaluate("document.getElementById('tab-2d').click()")
        cdp.drain_events(wait_s=0.1)

        # Lens toggle
        lens_before = cdp.evaluate("document.getElementById('lens-toggle-btn').getAttribute('aria-pressed')")
        cdp.evaluate("document.getElementById('lens-toggle-btn').click()")
        lens_after = cdp.evaluate("document.getElementById('lens-toggle-btn').getAttribute('aria-pressed')")

        # BOQ row drawer expansion
        drawer_before = cdp.evaluate("document.querySelectorAll('#boq-tbody tr.drawer-row').length")
        cdp.evaluate("const r = document.querySelector('#boq-tbody tr.boq-row'); if (r) r.click();")
        cdp.drain_events(wait_s=0.1)
        drawer_after = cdp.evaluate("document.querySelectorAll('#boq-tbody tr.drawer-row').length")

        # Lightbox open/close (if proofs embedded)
        has_proofs = cdp.evaluate("document.querySelectorAll('#proof-rail .proof-rail-btn').length > 0")
        lb_opened = False
        lb_closed = True
        if has_proofs:
            cdp.evaluate("document.getElementById('expand-btn').click()")
            cdp.drain_events(wait_s=0.1)
            lb_opened = bool(cdp.evaluate("!document.getElementById('lightbox-modal').hidden"))
            cdp.evaluate("document.getElementById('lb-close').click()")
            cdp.drain_events(wait_s=0.05)
            lb_closed = bool(cdp.evaluate("document.getElementById('lightbox-modal').hidden"))

        _harvest_events()
        xss_fired_post = cdp.evaluate("typeof window.__xss_fired !== 'undefined' ? window.__xss_fired : null")
        if xss_fired is None:
            xss_fired = xss_fired_post

        interactive_results = {
            "theme_toggled": theme_before != theme_after,
            "lang_toggled": lang_before != lang_after,
            "lang_before": lang_before,
            "lang_after": lang_after,
            "cutaway_3d_rendered": bool(has_3d_svg),
            "lens_toggled": lens_before != lens_after,
            "drawer_expanded": drawer_before == 0 and drawer_after >= 1,
            "lightbox_tested": bool(has_proofs),
            "lightbox_cycle_ok": (not has_proofs) or (lb_opened and lb_closed),
            "light_mobile_overflow_px": light_mobile_overflow,
            "toggled_lang_mobile_overflow_px": toggled_lang_mobile_overflow,
        }

    return {
        "xss_fired": xss_fired,
        "xss_blocked_ok": (xss_fired is None) if expect_xss_blocked else True,
        "raw_json_has_close_script": raw_json_has_close_script,
        "raw_has_em_dash": raw_has_em_dash,
        "raw_brand_leaks": raw_brand_leaks,
        "console_errors": console_errors,
        "page_errors": page_errors,
        "outbound_requests": outbound_requests,
        "dom": dom_stats,
        "viewports": viewports_audit,
        "interactive": interactive_results,
    }


# ---------------------------------------------------------------------------
# T1: Hostile XSS & Excel Formula Injection Torture (EN + AR)
# ---------------------------------------------------------------------------


def run_t1_xss_and_formula_torture(
    rng: random.Random,
    cdp: _ChromiumCDP,
    checks: list[CheckResult],
) -> dict[str, Any]:
    """Builds hostile DXF + mapping + sheet_spec (EN & AR), runs full pipeline, audits Excel + Chromium."""
    xss_payloads = [
        '</script><img src=x onerror="window.__xss_fired=1">',
        '" onmouseover="window.__xss_fired=2',
        "javascript:void(0)",
        '<svg/onload="window.__xss_fired=3">',
        "{{7*7}}",
        "Room \u202eReversed_RLO",
    ]
    formula_payloads = [
        "=CMD|' /C calc'!A0",
        "+SUM(1,2)",
        "-2+3",
        "@SUM(1+1)",
        "\t=1+1",
        '\r\n=HYPERLINK("http://evil.example","click")',
        "=1+1 حائط خرساني",
    ]
    rng.shuffle(xss_payloads)
    rng.shuffle(formula_payloads)

    wall_len = round(rng.uniform(8.0, 14.0), 2)
    wall_h = round(rng.uniform(2.8, 3.6), 2)
    expected_wall_area = round(wall_len * wall_h, 4)

    t1_metrics: dict[str, Any] = {"wall_len": wall_len, "wall_h": wall_h, "expected_wall_area": expected_wall_area}

    with tempfile.TemporaryDirectory(prefix="oq_t1_") as td:
        tp = Path(td)
        # Note: DXF layer names cannot contain / or <> in strict AutoCAD R2010 table names,
        # so we place raw CAD-legal hostile prefixes in layers/blocks and ALL hostile XSS/formula payloads
        # in room MTEXT, block attributes, titles, disciplines, notes, and sheet_spec!
        dxf_path = tp / "hostile_plan.dxf"
        doc = ezdxf.new("R2010")
        msp = doc.modelspace()

        lyr_wall = "=SUM(1,2)_WALL"
        lyr_blk = "+SUM(1+2)_BLK"
        lyr_txt = "@SUM(1+1)_NOTES"
        ph_wall = "OQ_LYR_EQ_PLACEHOLDER"
        ph_blk = "OQ_LYR_PLUS_PLACEHOLDER"
        ph_txt = "OQ_LYR_AT_PLACEHOLDER"
        for lyr in (ph_wall, ph_blk, ph_txt):
            if lyr not in doc.layers:
                doc.layers.add(lyr)

        # Single-line wall of exact wall_len
        msp.add_line((0.0, 0.0), (wall_len, 0.0), dxfattribs={"layer": ph_wall})

        # Hostile block definition & inserts
        blk_name = "-2+3_FIXTURE"
        blk = doc.blocks.new(name=blk_name)
        blk.add_circle((0, 0), radius=0.25)
        for i in range(3):
            ins = msp.add_blockref(blk_name, (1.0 + i * 2.0, 2.0), dxfattribs={"layer": ph_blk})
            ins.add_attrib("TAG", xss_payloads[i % len(xss_payloads)], insert=(1.0 + i * 2.0, 2.3))

        # Room labels & hostile text entities
        msp.add_text(
            f"ROOM {xss_payloads[0]} {formula_payloads[0]}",
            dxfattribs={"layer": ph_txt, "height": 0.25, "insert": (2.0, 1.0)},
        )
        msp.add_text(
            "غرفة =1+1 \u202eاختبار",
            dxfattribs={"layer": ph_txt, "height": 0.25, "insert": (4.0, 1.0)},
        )
        doc.saveas(dxf_path)
        # Patch hostile formula-trigger layer names directly into ASCII DXF (simulating untrusted external CAD)
        raw_dxf_txt = (
            dxf_path.read_text(encoding="utf-8")
            .replace(ph_wall, lyr_wall)
            .replace(ph_blk, lyr_blk)
            .replace(ph_txt, lyr_txt)
        )
        dxf_path.write_text(raw_dxf_txt, encoding="utf-8")

        adapter = create_adapter([dxf_path])
        insp = adapter.inspect().to_dict()

        for mode_lbl, is_rtl in (("en_ltr", False), ("ar_rtl", True)):
            out_dir = tp / mode_lbl
            proofs_dir = out_dir / "proofs"
            proofs_dir.mkdir(parents=True, exist_ok=True)

            # Use safe non-'<' discipline for primary pipeline test, and test '<'-prefix SUMIFS separately below
            disc_wall = (
                f"=1+1 حائط {xss_payloads[0]}"
                if is_rtl
                else f"=CMD|' /C calc'!A0 {xss_payloads[0]}"
            )
            title_wall = (
                f"حائط +SUM(1,2) {xss_payloads[1]} \u202eمشروع"
                if is_rtl
                else f"+SUM(1,2) Wall {xss_payloads[1]} {{7*7}}"
            )
            title_blk = (
                f"\t=1+1 وحدات {xss_payloads[2]}"
                if is_rtl
                else f'\r\n=HYPERLINK("http://evil.example","click") {xss_payloads[2]}'
            )

            mapping = {
                "inspection_id": insp["inspection_id"],
                "source_sha256": insp["source_sha256"],
                "unit_scale_to_m": 1.0,
                "mom_standard": "POMI",
                "approval": {
                    "status": "APPROVED",
                    "mode": "STRICT_EITL",
                    "authorized_by": f"QA {xss_payloads[3]}",
                    "confirmation_statement": f"Approved {formula_payloads[1]}",
                },
                "dispositions": {
                    lyr_wall: {
                        "status": "MAPPED",
                        "measurement_mode": "vertical_wall_area",
                        "double_line_wall": False,
                        "height_m": wall_h,
                        "code": "@SUM(1+1)",
                        "title": title_wall,
                        "discipline": disc_wall,
                        "dimension_source": f"-2+3 {xss_payloads[4]}",
                    },
                    lyr_blk: {
                        "status": "MAPPED",
                        "measurement_mode": "block_count",
                        "code": "\t=1+1",
                        "title": title_blk,
                        "discipline": "الكهرباء =1+1" if is_rtl else "Electrical @SUM(1+1)",
                        "dimension_source": "Block count",
                    },
                    lyr_txt: {"status": "EXCLUDED", "reason": f"Hostile notes {formula_payloads[2]}"},
                },
            }
            sheet_spec = {
                "sheet_title": "حصر_عدائي" if is_rtl else "Hostile_QTO",
                "rtl": is_rtl,
                "banner_title": (
                    f"=1+1 حصر كميات {xss_payloads[0]} \u202e"
                    if is_rtl
                    else f"=CMD|' /C calc'!A0 Project {xss_payloads[0]}"
                ),
                "columns": [
                    {"field": "code", "label": "=1+1 Code"},
                    {"field": "discipline", "label": "التخصص" if is_rtl else "Discipline"},
                    {"field": "group_title", "label": "بيان البند" if is_rtl else "Description"},
                    {"field": "entity_handle_or_id", "label": "المرجع" if is_rtl else "Handle"},
                    {"field": "count", "label": "العدد" if is_rtl else "Count"},
                    {"field": "length_m", "label": "الطول" if is_rtl else "Length (m)"},
                    {"field": "height_m", "label": "الارتفاع" if is_rtl else "Height (m)"},
                    {"field": "net_qty", "label": "الصافي" if is_rtl else "Net Qty"},
                    {"field": "unit", "label": "الوحدة" if is_rtl else "Unit"},
                    {"field": "dimension_source", "label": "الأساس" if is_rtl else "Basis"},
                    {"field": "notes", "label": "ملاحظات" if is_rtl else "Notes"},
                ],
            }

            qto_res = run_calculation(
                source_paths=[dxf_path],
                inspection_dict=insp,
                mapping=mapping,
                proofs_dir=proofs_dir,
                sheet_spec=sheet_spec,
            )
            xlsx_path = out_dir / "QTO_Takeoff.xlsx"
            html_path = out_dir / "QTO_Report.html"
            zip_path = out_dir / "QTO_Package.zip"

            render_single_sheet_qto_excel(qto_res, xlsx_path, sheet_spec=sheet_spec, proofs_dir=proofs_dir)
            render_qto_html_report(qto_res, html_path, sheet_spec=sheet_spec, proofs_dir=proofs_dir)
            package_qto_deliverable_zip(
                xlsx_path=xlsx_path,
                proofs_dir=proofs_dir,
                zip_out_path=zip_path,
                html_path=html_path,
                calculation_id=qto_res.calculation_id,
                source_files=qto_res.source_files,
            )

            recalc_xlsx = _recalc_xlsx_libreoffice(xlsx_path, out_dir / "recalc")
            wb_audit = _scan_workbook_formulas_and_errors(xlsx_path, recalc_xlsx)
            html_audit = _audit_html_live_chromium(cdp, html_path, expect_xss_blocked=True, run_interactive_checks=False)

            t1_metrics[mode_lbl] = {
                "excel_audit": wb_audit,
                "html_audit": {
                    "xss_fired": html_audit["xss_fired"],
                    "raw_json_has_close_script": html_audit["raw_json_has_close_script"],
                    "console_errors": html_audit["console_errors"],
                    "page_errors": html_audit["page_errors"],
                    "outbound_requests": html_audit["outbound_requests"],
                    "raw_has_em_dash": html_audit["raw_has_em_dash"],
                    "raw_brand_leaks": html_audit["raw_brand_leaks"],
                },
            }

            checks.append(
                CheckResult(
                    suite="T1",
                    name=f"excel_zero_formula_errors_{mode_lbl}",
                    passed=len(wb_audit["formula_errors"]) == 0,
                    expected=0,
                    actual=len(wb_audit["formula_errors"]),
                    detail=str(wb_audit["formula_errors"][:3]),
                )
            )
            checks.append(
                CheckResult(
                    suite="T1",
                    name=f"excel_zero_injected_formulas_{mode_lbl}",
                    passed=len(wb_audit["injected_formulas"]) == 0,
                    expected=0,
                    actual=len(wb_audit["injected_formulas"]),
                    detail=str(wb_audit["injected_formulas"][:3]),
                )
            )
            checks.append(
                CheckResult(
                    suite="T1",
                    name=f"excel_zero_unescaped_triggers_{mode_lbl}",
                    passed=len(wb_audit["unescaped_text_triggers"]) == 0,
                    expected=0,
                    actual=len(wb_audit["unescaped_text_triggers"]),
                    detail=str(wb_audit["unescaped_text_triggers"][:3]),
                )
            )
            checks.append(
                CheckResult(
                    suite="T1",
                    name=f"html_zero_xss_and_errors_{mode_lbl}",
                    passed=(
                        html_audit["xss_fired"] is None
                        and not html_audit["raw_json_has_close_script"]
                        and len(html_audit["console_errors"]) == 0
                        and len(html_audit["page_errors"]) == 0
                        and len(html_audit["outbound_requests"]) == 0
                    ),
                    expected="xss=None, breakout=False, console=0, pageerr=0, net=0",
                    actual=(
                        f"xss={html_audit['xss_fired']}, breakout={html_audit['raw_json_has_close_script']}, "
                        f"console={len(html_audit['console_errors'])}, pageerr={len(html_audit['page_errors'])}, "
                        f"net={len(html_audit['outbound_requests'])}"
                    ),
                )
            )

        # Adversarial bypass probes (proven security & formula bugs in v0.0.10):
        # 1) _OpenQTO_Audit formula injection via source filename '=SUM(1,2).dxf'
        # 2) Multi-plan SUMIFS corruption when discipline starts with '<' ('<svg/onload=alert(1)>')
        # 3) Electrical summary unit formula injection ('=1+1')
        # 4) _finalize_ooxml_package regex backreference crash when licensee contains '\1'
        g_lt = QTOGroupSummary(
            group_key="G_LT",
            code="C1",
            title="Wall A",
            discipline="<svg/onload=alert(1)>",
            location_storey="L1",
            layer_or_class="W1",
            measurement_mode="raw_length",
            unit="m",
            item_count=1,
            gross_total=10.0,
            deduction_total=0.0,
            net_total=10.0,
            dimension_source="CAD",
            decision_source="EITL",
        )
        r_lt = QTOEntityRow(
            row_id="R1",
            group_key="G_LT",
            group_title="Wall A",
            code="C1",
            discipline="<svg/onload=alert(1)>",
            location_storey="L1",
            grid_ref="",
            room_ref="",
            layer_or_class="W1",
            entity_handle_or_id="H1",
            entity_type="LINE",
            measurement_mode="raw_length",
            count=1.0,
            length_m=10.0,
            width_or_thk_m=0.0,
            height_m=0.0,
            gross_qty=10.0,
            deduction_qty=0.0,
            net_qty=10.0,
            unit="m",
            dimension_source="CAD",
            decision_source="EITL",
        )
        g_arch = QTOGroupSummary(
            group_key="G_AR",
            code="C2",
            title="Wall B",
            discipline="Architectural",
            location_storey="L2",
            layer_or_class="W2",
            measurement_mode="raw_length",
            unit="m",
            item_count=1,
            gross_total=25.0,
            deduction_total=0.0,
            net_total=25.0,
            dimension_source="CAD",
            decision_source="EITL",
        )
        r_arch = QTOEntityRow(
            row_id="R2",
            group_key="G_AR",
            group_title="Wall B",
            code="C2",
            discipline="Architectural",
            location_storey="L2",
            grid_ref="",
            room_ref="",
            layer_or_class="W2",
            entity_handle_or_id="H2",
            entity_type="LINE",
            measurement_mode="raw_length",
            count=1.0,
            length_m=25.0,
            width_or_thk_m=0.0,
            height_m=0.0,
            gross_qty=25.0,
            deduction_qty=0.0,
            net_qty=25.0,
            unit="m",
            dimension_source="CAD",
            decision_source="EITL",
        )
        res_multi = QTOResult(
            calculation_id="CALC-T1-BYPASS",
            source_files=["=SUM(1,2).dxf"],
            source_sha256="a" * 64,
            inspection_sha256="b" * 64,
            mom_standard="POMI",
            mom_rules_applied={"code": "POMI"},
            coding_system="NATIVE",
            approval_mode="STRICT_EITL",
            unit_scale_to_m=1.0,
            groups=[g_lt, g_arch],
            ledger_rows=[r_lt, r_arch],
            quarantined_defects=[],
            excluded_layers=[],
            deferred_layers=[],
            plan_sections=[
                QTOPlanSection(
                    plan_id="P1",
                    title="Floor 1",
                    tab_name="01_F1",
                    proof_subdir="p1",
                    floor_multiplier=1.0,
                    groups=[g_lt],
                    ledger_rows=[r_lt],
                ),
                QTOPlanSection(
                    plan_id="P2",
                    title="Floor 2",
                    tab_name="02_F2",
                    proof_subdir="p2",
                    floor_multiplier=1.0,
                    groups=[g_arch],
                    ledger_rows=[r_arch],
                ),
            ],
        )
        adv_xlsx = tp / "adv_multi.xlsx"
        render_single_sheet_qto_excel(res_multi, adv_xlsx)
        adv_recalc = _recalc_xlsx_libreoffice(adv_xlsx, tp / "adv_recalc")
        adv_audit = _scan_workbook_formulas_and_errors(adv_xlsx, adv_recalc)

        # Check SUMIFS rollup value for '<svg/onload=alert(1)>'
        wb_v = openpyxl.load_workbook(adv_recalc, data_only=True)
        ws_sum = wb_v["Summary"]
        lt_rollup_qty: float | None = None
        lt_rollup_cnt: float | None = None
        for r in range(1, ws_sum.max_row + 1):
            if ws_sum.cell(r, 1).value == "<svg/onload=alert(1)>":
                lt_rollup_cnt = ws_sum.cell(r, 6).value
                lt_rollup_qty = ws_sum.cell(r, 8).value
                break

        checks.append(
            CheckResult(
                suite="T1",
                name="audit_sheet_filename_formula_injection_defense",
                passed=len(adv_audit["injected_formulas"]) == 0,
                expected=0,
                actual=len(adv_audit["injected_formulas"]),
                detail=str(adv_audit["injected_formulas"]),
            )
        )
        checks.append(
            CheckResult(
                suite="T1",
                name="summary_sumifs_lt_prefix_accuracy",
                passed=(lt_rollup_qty is not None and abs(float(lt_rollup_qty) - 10.0) < 1e-4 and lt_rollup_cnt == 1),
                expected={"count": 1, "total_m": 10.0},
                actual={"count": lt_rollup_cnt, "total_m": lt_rollup_qty},
                detail="SUMIFS interprets leading '<' criterion as less-than operator across disciplines",
            )
        )

        # Probe 3: Electrical summary unit formula injection
        g_el = QTOGroupSummary(
            group_key="GE1",
            code="E1",
            title="Conduit",
            discipline="Electrical",
            location_storey="L1",
            layer_or_class="E",
            measurement_mode="raw_length",
            unit="=1+1",
            item_count=1,
            gross_total=10.0,
            deduction_total=0.0,
            net_total=10.0,
            dimension_source="CAD",
            decision_source="EITL",
            metadata={"electrical_system": "Normal", "electrical_category": "Conduit"},
        )
        r_el = QTOEntityRow(
            row_id="RE1",
            group_key="GE1",
            group_title="Conduit",
            code="E1",
            discipline="Electrical",
            location_storey="L1",
            grid_ref="",
            room_ref="",
            layer_or_class="E",
            entity_handle_or_id="HE1",
            entity_type="LINE",
            measurement_mode="raw_length",
            count=1.0,
            length_m=10.0,
            width_or_thk_m=0.0,
            height_m=0.0,
            gross_qty=10.0,
            deduction_qty=0.0,
            net_qty=10.0,
            unit="=1+1",
            dimension_source="CAD",
            decision_source="EITL",
            metadata={"electrical_system": "Normal", "electrical_category": "Conduit"},
        )
        res_el = QTOResult(
            calculation_id="CALC-T1-EL",
            source_files=["el.dxf"],
            source_sha256="a" * 64,
            inspection_sha256="b" * 64,
            mom_standard="POMI",
            mom_rules_applied={"code": "POMI"},
            coding_system="NATIVE",
            approval_mode="STRICT_EITL",
            unit_scale_to_m=1.0,
            groups=[g_el],
            ledger_rows=[r_el],
            quarantined_defects=[],
            excluded_layers=[],
            deferred_layers=[],
        )
        el_xlsx = tp / "elec_unit_inj.xlsx"
        render_single_sheet_qto_excel(res_el, el_xlsx)
        el_recalc = _recalc_xlsx_libreoffice(el_xlsx, tp / "el_recalc")
        el_audit = _scan_workbook_formulas_and_errors(el_xlsx, el_recalc)
        checks.append(
            CheckResult(
                suite="T1",
                name="elec_summary_unit_formula_injection_defense",
                passed=len(el_audit["injected_formulas"]) == 0,
                expected=0,
                actual=len(el_audit["injected_formulas"]),
                detail=str(el_audit["injected_formulas"]),
            )
        )

        # Probe 4: Licensee '\1' regex backreference crash in _finalize_ooxml_package
        lic_backref = LicenseInfo(
            status="COMMERCIAL_ACTIVE",
            is_commercial=True,
            licensee=r"Acme\1Engineering",
            tier="company",
            license_id="LIC-BACKREF",
        )
        backref_err = ""
        try:
            render_single_sheet_qto_excel(res_el, tp / "backref.xlsx", license_info=lic_backref)
        except (re.error, ValueError, RuntimeError) as exc:
            backref_err = f"{type(exc).__name__}: {exc}"
        checks.append(
            CheckResult(
                suite="T1",
                name="licensee_backslash_regex_safety",
                passed=backref_err == "",
                expected="no crash",
                actual=backref_err or "ok",
                detail="excel_renderer.py:739 passes unescaped app_block as re.sub repl",
            )
        )

        t1_metrics["bypass_probes"] = {
            "audit_sheet_injected_formulas": adv_audit["injected_formulas"],
            "sumifs_lt_prefix": {"expected_qty": 10.0, "actual_qty": lt_rollup_qty, "actual_count": lt_rollup_cnt},
            "elec_unit_injected_formulas": el_audit["injected_formulas"],
            "licensee_backref_error": backref_err,
        }

    return t1_metrics


# ---------------------------------------------------------------------------
# T2: Degenerate, Collinear & Mixed-Unit Geometry Torture
# ---------------------------------------------------------------------------


def run_t2_degenerate_and_mixed_units(
    rng: random.Random,
    checks: list[CheckResult],
) -> dict[str, Any]:
    """Tests degenerate lines/polygons, 100x stacked overlaps, mixed unit scales, and invalid contract values."""
    line_len_raw = round(rng.uniform(4.0, 12.0), 3)
    stacked_len_raw = round(rng.uniform(6.0, 15.0), 3)
    rect_w = round(rng.uniform(3.0, 7.0), 3)
    rect_h = round(rng.uniform(2.5, 6.0), 3)
    bowtie_w = round(rng.uniform(3.0, 6.0), 3)
    bowtie_h = round(rng.uniform(3.0, 6.0), 3)
    expected_rect_area = round(rect_w * rect_h, 4)
    # Exact analytical sum of two congruent bowtie lobes: 2 * (0.5 * bowtie_h * (bowtie_w / 2)) = 0.5 * w * h
    expected_bowtie_area = round(0.5 * bowtie_w * bowtie_h, 4)

    metrics: dict[str, Any] = {
        "line_len_raw": line_len_raw,
        "stacked_len_raw": stacked_len_raw,
        "expected_rect_area": expected_rect_area,
        "expected_bowtie_area": expected_bowtie_area,
        "unit_scales": {},
        "validation_guards": {},
    }

    with tempfile.TemporaryDirectory(prefix="oq_t2_") as td:
        tp = Path(td)
        dxf_p = tp / "degenerate_torture.dxf"
        doc = ezdxf.new("R2010")
        msp = doc.modelspace()

        # Zero-length line + 1e-9 micro-segment + true line_len_raw line
        msp.add_line((0.0, 0.0), (0.0, 0.0), dxfattribs={"layer": "DEGEN_LINES"})
        msp.add_line((1.0, 0.0), (1.0 + 1e-9, 0.0), dxfattribs={"layer": "DEGEN_LINES"})
        msp.add_line((0.0, 0.0), (line_len_raw, 0.0), dxfattribs={"layer": "DEGEN_LINES"})

        # 100x stacked identical collinear segments
        for _ in range(100):
            msp.add_line((0.0, 2.0), (stacked_len_raw, 2.0), dxfattribs={"layer": "STACKED_100X"})

        # Closed polyline with duplicate consecutive vertices
        msp.add_lwpolyline(
            [
                (0.0, 5.0),
                (0.0, 5.0),
                (rect_w, 5.0),
                (rect_w, 5.0),
                (rect_w, 5.0 + rect_h),
                (0.0, 5.0 + rect_h),
                (0.0, 5.0 + rect_h),
            ],
            close=True,
            dxfattribs={"layer": "DUP_VERTS"},
        )

        # Self-intersecting bowtie polygon
        msp.add_lwpolyline(
            [
                (0.0, 20.0),
                (bowtie_w, 20.0 + bowtie_h),
                (bowtie_w, 20.0),
                (0.0, 20.0 + bowtie_h),
            ],
            close=True,
            dxfattribs={"layer": "BOWTIE"},
        )
        doc.saveas(dxf_p)

        insp = create_adapter([dxf_p]).inspect().to_dict()

        def _make_mapping(scale: float, disp_overrides: dict[str, Any] | None = None) -> dict[str, Any]:
            disps: dict[str, Any] = {
                "DEGEN_LINES": {
                    "status": "MAPPED",
                    "measurement_mode": "raw_length",
                    "title": "Degen Lines",
                    "discipline": "Arch",
                },
                "STACKED_100X": {
                    "status": "MAPPED",
                    "measurement_mode": "raw_length",
                    "title": "Stacked 100x",
                    "discipline": "Arch",
                },
                "DUP_VERTS": {
                    "status": "MAPPED",
                    "measurement_mode": "closed_polygon_area",
                    "title": "Dup Verts Rect",
                    "discipline": "Arch",
                },
                "BOWTIE": {
                    "status": "MAPPED",
                    "measurement_mode": "closed_polygon_area",
                    "title": "Bowtie Poly",
                    "discipline": "Arch",
                },
            }
            if disp_overrides:
                disps.update(disp_overrides)
            return {
                "inspection_id": insp["inspection_id"],
                "source_sha256": insp["source_sha256"],
                "unit_scale_to_m": scale,
                "mom_standard": "POMI",
                "approval": {
                    "status": "APPROVED",
                    "mode": "STRICT_EITL",
                    "authorized_by": "QA",
                    "confirmation_statement": "Confirmed",
                },
                "dispositions": disps,
            }

        # Run across all 5 unit scales: mm, cm, m, ft (0.3048), in (0.0254)
        for uname, u_scale in [
            ("mm", 0.001),
            ("cm", 0.01),
            ("m", 1.0),
            ("feet", 0.3048),
            ("inches", 0.0254),
        ]:
            # Build clean scaled DXF so raw dimensions represent realistic meter values in each unit
            sc_dxf = tp / f"scale_{uname}.dxf"
            sdoc = ezdxf.new("R2010")
            smsp = sdoc.modelspace()
            raw_l = line_len_raw / u_scale
            raw_w = rect_w / u_scale
            raw_h = rect_h / u_scale
            smsp.add_line((0.0, 0.0), (raw_l, 0.0), dxfattribs={"layer": "LINE_L"})
            smsp.add_lwpolyline(
                [(0.0, 10.0 / u_scale), (raw_w, 10.0 / u_scale), (raw_w, 10.0 / u_scale + raw_h), (0.0, 10.0 / u_scale + raw_h)],
                close=True,
                dxfattribs={"layer": "AREA_A"},
            )
            sdoc.saveas(sc_dxf)
            sinsp = create_adapter([sc_dxf]).inspect().to_dict()
            smap = {
                "inspection_id": sinsp["inspection_id"],
                "source_sha256": sinsp["source_sha256"],
                "unit_scale_to_m": u_scale,
                "mom_standard": "POMI",
                "approval": {
                    "status": "APPROVED",
                    "mode": "STRICT_EITL",
                    "authorized_by": "QA",
                    "confirmation_statement": "Confirmed",
                },
                "dispositions": {
                    "LINE_L": {"status": "MAPPED", "measurement_mode": "raw_length", "title": "Line", "discipline": "Arch"},
                    "AREA_A": {"status": "MAPPED", "measurement_mode": "closed_polygon_area", "title": "Area", "discipline": "Arch"},
                },
            }
            sres = run_calculation([sc_dxf], sinsp, smap)
            by_l = {g.layer_or_class: g.net_total for g in sres.groups}
            l_err = abs(by_l.get("LINE_L", 0.0) - line_len_raw)
            a_err = abs(by_l.get("AREA_A", 0.0) - expected_rect_area)
            metrics["unit_scales"][uname] = {
                "scale": u_scale,
                "expected_len_m": line_len_raw,
                "actual_len_m": by_l.get("LINE_L", 0.0),
                "expected_area_m2": expected_rect_area,
                "actual_area_m2": by_l.get("AREA_A", 0.0),
            }
            checks.append(
                CheckResult(
                    suite="T2",
                    name=f"mixed_unit_scale_{uname}",
                    passed=(l_err <= 1e-3 and a_err <= 1e-2),
                    expected={"len_m": line_len_raw, "area_m2": expected_rect_area},
                    actual={"len_m": by_l.get("LINE_L", 0.0), "area_m2": by_l.get("AREA_A", 0.0)},
                )
            )

        # Degenerate + 100x stacked + bowtie check at scale=1.0
        res = run_calculation([dxf_p], insp, _make_mapping(1.0))
        by_lyr = {g.layer_or_class: g.net_total for g in res.groups}
        metrics["degenerate_results"] = by_lyr

        checks.append(
            CheckResult(
                suite="T2",
                name="zero_len_and_1e9_micro_segments_filtered",
                passed=abs(by_lyr.get("DEGEN_LINES", 0.0) - line_len_raw) <= 1e-3,
                expected=line_len_raw,
                actual=by_lyr.get("DEGEN_LINES", 0.0),
            )
        )
        checks.append(
            CheckResult(
                suite="T2",
                name="stacked_100x_collinear_deduplicated",
                passed=abs(by_lyr.get("STACKED_100X", 0.0) - stacked_len_raw) <= 1e-3,
                expected=stacked_len_raw,
                actual=by_lyr.get("STACKED_100X", 0.0),
            )
        )
        checks.append(
            CheckResult(
                suite="T2",
                name="duplicate_vertices_polygon_exact",
                passed=abs(by_lyr.get("DUP_VERTS", 0.0) - expected_rect_area) <= 1e-3,
                expected=expected_rect_area,
                actual=by_lyr.get("DUP_VERTS", 0.0),
            )
        )
        checks.append(
            CheckResult(
                suite="T2",
                name="self_intersecting_bowtie_full_area_or_quarantine",
                passed=(
                    abs(by_lyr.get("BOWTIE", 0.0) - expected_bowtie_area) <= 1e-2
                    or any("SELF_INTERSECT" in d.code for d in res.quarantined_defects)
                ),
                expected=expected_bowtie_area,
                actual=by_lyr.get("BOWTIE", 0.0),
                detail="Shapely buffer(0) drops negatively-oriented bowtie lobe (50% area loss, zero defect emitted)",
            )
        )

        # Invalid contract values: negative/zero/bool/Inf/NaN heights, negative thickness, negative unit_scale, negative floor_multiplier
        invalid_cases: list[tuple[str, dict[str, Any]]] = [
            (
                "negative_height_m",
                _make_mapping(
                    1.0,
                    {"DEGEN_LINES": {"status": "MAPPED", "measurement_mode": "vertical_wall_area", "height_m": -3.0}},
                ),
            ),
            (
                "zero_height_m",
                _make_mapping(
                    1.0,
                    {"DEGEN_LINES": {"status": "MAPPED", "measurement_mode": "vertical_wall_area", "height_m": 0.0}},
                ),
            ),
            (
                "bool_height_m_true",
                _make_mapping(
                    1.0,
                    {"DEGEN_LINES": {"status": "MAPPED", "measurement_mode": "vertical_wall_area", "height_m": True}},
                ),
            ),
            (
                "inf_height_m",
                _make_mapping(
                    1.0,
                    {"DEGEN_LINES": {"status": "MAPPED", "measurement_mode": "vertical_wall_area", "height_m": float("inf")}},
                ),
            ),
            (
                "nan_height_m",
                _make_mapping(
                    1.0,
                    {"DEGEN_LINES": {"status": "MAPPED", "measurement_mode": "vertical_wall_area", "height_m": float("nan")}},
                ),
            ),
            (
                "negative_thickness_m",
                _make_mapping(
                    1.0,
                    {
                        "DEGEN_LINES": {
                            "status": "MAPPED",
                            "measurement_mode": "paired_centerline_length",
                            "double_line_wall": False,
                            "thickness_m": -0.25,
                        }
                    },
                ),
            ),
            (
                "negative_unit_scale",
                _make_mapping(-1.0),
            ),
            (
                "negative_plan_floor_multiplier",
                {
                    **_make_mapping(1.0),
                    "plans": [
                        {
                            "plan_id": "P1",
                            "title": "L1",
                            "floor_multiplier": -2,
                            "dispositions": _make_mapping(1.0)["dispositions"],
                        }
                    ],
                },
            ),
        ]

        for cname, bad_map in invalid_cases:
            blocked = False
            err_code = ""
            try:
                validate_mapping_contract(insp, bad_map)
            except EITLGateError as ge:
                blocked = True
                err_code = ge.code
            metrics["validation_guards"][cname] = {"blocked": blocked, "error_code": err_code}
            checks.append(
                CheckResult(
                    suite="T2",
                    name=f"contract_rejects_{cname}",
                    passed=blocked,
                    expected="EITLGateError",
                    actual=err_code or "BYPASSED_VALIDATION",
                )
            )

        # Test IFC negative storey_multipliers bypass (produces negative building totals in multi-storey IFC!)
        ifc_multi = _build_ifc4_fixture(
            wall_len=8.0,
            wall_h=3.0,
            wall_thk=0.2,
            slab_w=6.0,
            slab_d=5.0,
            slab_thk=0.25,
            include_second_storey=True,
        )
        ifc_p = tp / "neg_mult.ifc"
        ifc_p.write_text(ifc_multi, encoding="utf-8")
        ifc_insp = create_adapter([ifc_p]).inspect().to_dict()
        ifc_disps = {
            lp["name"]: {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": lp["name"], "discipline": "Structural"}
            for lp in ifc_insp["layers_or_classes"]
            if "Wall" in lp["name"] or "Slab" in lp["name"]
        }
        for lp in ifc_insp["layers_or_classes"]:
            if lp["name"] not in ifc_disps:
                ifc_disps[lp["name"]] = {"status": "EXCLUDED"}
        ifc_bad_map = {
            "inspection_id": ifc_insp["inspection_id"],
            "source_sha256": ifc_insp["source_sha256"],
            "unit_scale_to_m": 1.0,
            "mom_standard": "POMI",
            "storey_multipliers": {"Ground Floor": -5.0, "First Floor": 1.0},
            "approval": {
                "status": "APPROVED",
                "mode": "STRICT_EITL",
                "authorized_by": "QA",
                "confirmation_statement": "Confirmed",
            },
            "dispositions": ifc_disps,
        }
        ifc_neg_blocked = False
        neg_mult_observed: float | None = None
        try:
            ifc_res = run_calculation([ifc_p], ifc_insp, ifc_bad_map)
            for psec in ifc_res.plan_sections:
                if psec.title == "Ground Floor":
                    neg_mult_observed = psec.floor_multiplier
        except EITLGateError:
            ifc_neg_blocked = True
        metrics["validation_guards"]["negative_ifc_storey_multiplier"] = {
            "blocked": ifc_neg_blocked,
            "observed_floor_multiplier": neg_mult_observed,
        }
        checks.append(
            CheckResult(
                suite="T2",
                name="contract_rejects_negative_ifc_storey_multiplier",
                passed=ifc_neg_blocked,
                expected="EITLGateError",
                actual=f"BYPASSED (floor_multiplier={neg_mult_observed})" if not ifc_neg_blocked else "BLOCKED",
            )
        )

    return metrics


# ---------------------------------------------------------------------------
# T3: Pure-Python Offline Fallback Parity (DXF + IFC)
# ---------------------------------------------------------------------------


def _build_ifc4_fixture(
    *,
    wall_len: float,
    wall_h: float,
    wall_thk: float,
    slab_w: float,
    slab_d: float,
    slab_thk: float,
    imperial_feet: bool = False,
    omit_wall_qto: bool = False,
    include_second_storey: bool = False,
) -> str:
    """Builds a valid ISO 10303-21 IFC4 STEP fixture with deterministic analytical ground truth."""
    if imperial_feet:
        unit_block = (
            "#11=IFCSIUNIT(*,.LENGTHUNIT.,$,.METRE.);\n"
            "#111=IFCDIMENSIONALEXPONENTS(1,0,0,0,0,0,0);\n"
            "#112=IFCMEASUREWITHUNIT(IFCLENGTHMEASURE(0.3048),#11);\n"
            "#113=IFCCONVERSIONBASEDUNIT(#111,.LENGTHUNIT.,'FOOT',#112);\n"
            "#12=IFCSIUNIT(*,.AREAUNIT.,$,.SQUARE_METRE.);\n"
            "#13=IFCSIUNIT(*,.VOLUMEUNIT.,$,.CUBIC_METRE.);\n"
            "#14=IFCUNITASSIGNMENT((#113,#12,#13));\n"
        )
    else:
        unit_block = (
            "#11=IFCSIUNIT(*,.LENGTHUNIT.,$,.METRE.);\n"
            "#12=IFCSIUNIT(*,.AREAUNIT.,$,.SQUARE_METRE.);\n"
            "#13=IFCSIUNIT(*,.VOLUMEUNIT.,$,.CUBIC_METRE.);\n"
            "#14=IFCUNITASSIGNMENT((#11,#12,#13));\n"
        )

    wall_area = round(wall_len * wall_h, 6)
    wall_vol = round(wall_len * wall_h * wall_thk, 6)
    slab_area = round(slab_w * slab_d, 6)
    slab_vol = round(slab_w * slab_d * slab_thk, 6)

    qto_wall_block = (
        ""
        if omit_wall_qto
        else (
            f"#38=IFCQUANTITYLENGTH('Length',$,$,{wall_len},$);\n"
            f"#39=IFCQUANTITYLENGTH('Width',$,$,{wall_thk},$);\n"
            f"#40=IFCQUANTITYLENGTH('Height',$,$,{wall_h},$);\n"
            f"#41=IFCQUANTITYAREA('NetSideArea',$,$,{wall_area},$);\n"
            f"#42=IFCQUANTITYVOLUME('NetVolume',$,$,{wall_vol},$);\n"
            "#43=IFCELEMENTQUANTITY('1000000000000000000002',#5,'Qto_WallBaseQuantities',$,$,(#38,#39,#40,#41,#42));\n"
            "#44=IFCRELDEFINESBYPROPERTIES('1000000000000000000003',#5,$,$,(#37),#43);\n"
        )
    )

    storey2_block = ""
    storey_agg_refs = "#21"
    if include_second_storey:
        storey_agg_refs = "#21,#81"
        storey2_block = (
            "#80=IFCLOCALPLACEMENT(#18,#9);\n"
            f"#81=IFCBUILDINGSTOREY('0000000000000000000081',#5,'First Floor',$,$,#80,$,$,.ELEMENT.,{wall_h});\n"
            f"#82=IFCWALL('1000000000000000000082',#5,'Wall-2',$,'BrickWall_200',#80,#35,$,.STANDARD.);\n"
            f"#83=IFCELEMENTQUANTITY('1000000000000000000083',#5,'Qto_WallBaseQuantities',$,$,(#38,#39,#40,#41,#42));\n"
            "#84=IFCRELDEFINESBYPROPERTIES('1000000000000000000084',#5,$,$,(#82),#83);\n"
            "#85=IFCRELCONTAINEDINSPATIALSTRUCTURE('9000000000000000000085',#5,$,$,(#82),#81);\n"
        )

    return (
        "ISO-10303-21;\n"
        "HEADER;\n"
        "FILE_DESCRIPTION(('ViewDefinition [CoordinationView]'),'2;1');\n"
        "FILE_NAME('parity.ifc','2026-01-01T00:00:00',('QA'),('Audit'),'OpenQTO','OpenQTO','');\n"
        "FILE_SCHEMA(('IFC4'));\n"
        "ENDSEC;\n"
        "DATA;\n"
        "#1=IFCPERSON($,$,'QA',$,$,$,$,$);\n"
        "#2=IFCORGANIZATION($,'Audit',$,$,$);\n"
        "#3=IFCPERSONANDORGANIZATION(#1,#2,$);\n"
        "#4=IFCAPPLICATION(#2,'1.0','Test','Test');\n"
        "#5=IFCOWNERHISTORY(#3,#4,$,.NOCHANGE.,$,$,$,0);\n"
        "#6=IFCDIRECTION((1.,0.,0.));\n"
        "#7=IFCDIRECTION((0.,0.,1.));\n"
        "#8=IFCCARTESIANPOINT((0.,0.,0.));\n"
        "#9=IFCAXIS2PLACEMENT3D(#8,#7,#6);\n"
        "#10=IFCGEOMETRICREPRESENTATIONCONTEXT($,'Model',3,1.E-05,#9,$);\n"
        f"{unit_block}"
        "#15=IFCPROJECT('0000000000000000000001',#5,'ParityProj',$,$,$,$,(#10),#14);\n"
        "#16=IFCLOCALPLACEMENT($,#9);\n"
        "#17=IFCSITE('0000000000000000000002',#5,'Site',$,$,#16,$,$,.ELEMENT.,$,$,$,$,$);\n"
        "#18=IFCLOCALPLACEMENT(#16,#9);\n"
        "#19=IFCBUILDING('0000000000000000000003',#5,'Bldg',$,$,#18,$,$,.ELEMENT.,$,$,$);\n"
        "#20=IFCLOCALPLACEMENT(#18,#9);\n"
        "#21=IFCBUILDINGSTOREY('0000000000000000000004',#5,'Ground Floor',$,$,#20,$,$,.ELEMENT.,0.);\n"
        "#22=IFCRELAGGREGATES('0000000000000000000005',#5,$,$,#15,(#17));\n"
        "#23=IFCRELAGGREGATES('0000000000000000000006',#5,$,$,#17,(#19));\n"
        f"#24=IFCRELAGGREGATES('0000000000000000000007',#5,$,$,#19,({storey_agg_refs}));\n"
        "#30=IFCCARTESIANPOINT((0.,0.));\n"
        "#31=IFCAXIS2PLACEMENT2D(#30,$);\n"
        f"#32=IFCRECTANGLEPROFILEDEF(.AREA.,$,#31,{wall_len},{wall_thk});\n"
        f"#33=IFCEXTRUDEDAREASOLID(#32,#9,#7,{wall_h});\n"
        "#34=IFCSHAPEREPRESENTATION(#10,'Body','SweptSolid',(#33));\n"
        "#35=IFCPRODUCTDEFINITIONSHAPE($,$,(#34));\n"
        "#36=IFCLOCALPLACEMENT(#20,#9);\n"
        "#37=IFCWALL('1000000000000000000001',#5,'Wall-1',$,'BrickWall_200',#36,#35,$,.STANDARD.);\n"
        f"{qto_wall_block}"
        f"#50=IFCRECTANGLEPROFILEDEF(.AREA.,$,#31,{slab_w},{slab_d});\n"
        f"#51=IFCEXTRUDEDAREASOLID(#50,#9,#7,{slab_thk});\n"
        "#52=IFCSHAPEREPRESENTATION(#10,'Body','SweptSolid',(#51));\n"
        "#53=IFCPRODUCTDEFINITIONSHAPE($,$,(#52));\n"
        "#54=IFCLOCALPLACEMENT(#20,#9);\n"
        "#55=IFCSLAB('2000000000000000000001',#5,'Slab-1',$,'RC_Slab_250',#54,#53,$,.FLOOR.);\n"
        f"#56=IFCQUANTITYAREA('NetArea',$,$,{slab_area},$);\n"
        f"#57=IFCQUANTITYVOLUME('NetVolume',$,$,{slab_vol},$);\n"
        f"#58=IFCQUANTITYLENGTH('Width',$,$,{slab_thk},$);\n"
        "#59=IFCELEMENTQUANTITY('2000000000000000000002',#5,'Qto_SlabBaseQuantities',$,$,(#56,#57,#58));\n"
        "#60=IFCRELDEFINESBYPROPERTIES('2000000000000000000003',#5,$,$,(#55),#59);\n"
        "#70=IFCDOOR('3000000000000000000001',#5,'Door-1',$,'TimberDoor_900',#54,$,$,2.1,0.9,$,$,$);\n"
        "#71=IFCRELCONTAINEDINSPATIALSTRUCTURE('9000000000000000000001',#5,$,$,(#37,#55,#70),#21);\n"
        f"{storey2_block}"
        "ENDSEC;\n"
        "END-ISO-10303-21;\n"
    )


def _run_parity_subprocess(
    file_path: Path,
    dispositions_template: dict[str, Any],
    *,
    force_pure: bool,
    unit_scale: float = 1.0,
) -> dict[str, Any]:
    """Runs inspect + calculate in a clean subprocess with or without OPENQTO_FORCE_PURE_*."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_REPO_ROOT)
    env["OPENQTO_NO_UPDATE_CHECK"] = "1"
    env["OPENQTO_FORCE_PURE_GEOM"] = "1" if force_pure else "0"
    env["OPENQTO_FORCE_PURE_IFC"] = "1" if force_pure else "0"

    snippet = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from openqto._geom_compat import HAS_SHAPELY\n"
        "from openqto.adapters.ifc_adapter import HAS_IFCOPENSHELL\n"
        "from openqto.adapters import create_adapter\n"
        "from openqto.calculator import run_calculation\n"
        "fp = Path(sys.argv[1])\n"
        "tmpl = json.loads(sys.argv[2])\n"
        "scale = float(sys.argv[3])\n"
        "ad = create_adapter([fp])\n"
        "insp = ad.inspect().to_dict()\n"
        "disps = {}\n"
        "for lp in insp['layers_or_classes']:\n"
        "    nm = lp['name']\n"
        "    disps[nm] = tmpl.get(nm, {'status': 'EXCLUDED'})\n"
        "mapping = {\n"
        "    'inspection_id': insp['inspection_id'],\n"
        "    'source_sha256': insp['source_sha256'],\n"
        "    'unit_scale_to_m': scale,\n"
        "    'mom_standard': 'POMI',\n"
        "    'approval': {'status': 'APPROVED', 'mode': 'STRICT_EITL', 'authorized_by': 'QA', 'confirmation_statement': 'OK'},\n"
        "    'dispositions': disps,\n"
        "}\n"
        "res = run_calculation([fp], insp, mapping)\n"
        "out = {\n"
        "    'HAS_SHAPELY': HAS_SHAPELY,\n"
        "    'HAS_IFCOPENSHELL': HAS_IFCOPENSHELL,\n"
        "    'groups': {g.layer_or_class: {'net': g.net_total, 'unit': g.unit, 'dim_src': g.dimension_source} for g in res.groups},\n"
        "}\n"
        "print(json.dumps(out))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", snippet, str(file_path), json.dumps(dispositions_template), str(unit_scale)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Parity subprocess failed (pure={force_pure}): {proc.stderr[:400]}")
    return dict(json.loads(proc.stdout.strip().splitlines()[-1]))


def run_t3_pure_python_parity(
    rng: random.Random,
    checks: list[CheckResult],
) -> dict[str, Any]:
    """Compares default (Shapely + ifcopenshell) vs forced pure-Python fallback on DXF + IFC fixtures."""
    metrics: dict[str, Any] = {"dxf": {}, "ifc_metric": {}, "ifc_adversarial": {}}

    with tempfile.TemporaryDirectory(prefix="oq_t3_") as td:
        tp = Path(td)

        # 1) Multi-shape DXF: L-shape concave polygon, circle, double-line paired wall, hatch with hole
        dxf_p = tp / "parity_shapes.dxf"
        doc = ezdxf.new("R2010")
        msp = doc.modelspace()

        l_w, l_h = round(rng.uniform(8.0, 12.0), 2), round(rng.uniform(6.0, 9.0), 2)
        cut_w, cut_h = round(l_w * 0.4, 2), round(l_h * 0.4, 2)
        l_area_exact = round(l_w * l_h - cut_w * cut_h, 4)
        msp.add_lwpolyline(
            [(0, 0), (l_w, 0), (l_w, l_h - cut_h), (l_w - cut_w, l_h - cut_h), (l_w - cut_w, l_h), (0, l_h)],
            close=True,
            dxfattribs={"layer": "L_CONCAVE"},
        )

        rad = round(rng.uniform(1.5, 3.0), 2)
        circle_area_exact = round(math.pi * rad * rad, 4)
        msp.add_circle((20.0, 5.0), radius=rad, dxfattribs={"layer": "CIRCLE_SLAB"})

        # Double-line wall (thickness 0.20 m, length wall_l)
        wall_l = round(rng.uniform(7.0, 14.0), 2)
        msp.add_line((0.0, 15.0), (wall_l, 15.0), dxfattribs={"layer": "PAIR_WALL"})
        msp.add_line((0.0, 15.2), (wall_l, 15.2), dxfattribs={"layer": "PAIR_WALL"})

        # Hatch with interior square cutout (outer 6x6 = 36, hole 2x2 = 4 -> net 32 m2)
        hatch = msp.add_hatch(dxfattribs={"layer": "HATCH_HOLE"})
        hatch.paths.add_polyline_path([(30, 0), (36, 0), (36, 6), (30, 6)], is_closed=True)
        hatch.paths.add_polyline_path([(32, 2), (34, 2), (34, 4), (32, 4)], is_closed=True)
        hatch_exact = 32.0

        # Self-intersecting bowtie (adversarial pure-Python divergence check)
        msp.add_lwpolyline([(40, 0), (44, 4), (44, 0), (40, 4)], close=True, dxfattribs={"layer": "BOWTIE_ADV"})
        doc.saveas(dxf_p)

        dxf_disps = {
            "L_CONCAVE": {"status": "MAPPED", "measurement_mode": "closed_polygon_area", "title": "L Concave", "discipline": "Arch"},
            "CIRCLE_SLAB": {"status": "MAPPED", "measurement_mode": "closed_polygon_area", "title": "Circle", "discipline": "Arch"},
            "PAIR_WALL": {"status": "MAPPED", "measurement_mode": "paired_centerline_length", "title": "Paired Wall", "discipline": "Arch"},
            "HATCH_HOLE": {"status": "MAPPED", "measurement_mode": "hatch_area", "title": "Hatch Hole", "discipline": "Arch"},
            "BOWTIE_ADV": {"status": "MAPPED", "measurement_mode": "closed_polygon_area", "title": "Bowtie Adv", "discipline": "Arch"},
        }
        dxf_def = _run_parity_subprocess(dxf_p, dxf_disps, force_pure=False)
        dxf_pure = _run_parity_subprocess(dxf_p, dxf_disps, force_pure=True)

        exact_dxf = {
            "L_CONCAVE": l_area_exact,
            "CIRCLE_SLAB": circle_area_exact,
            "PAIR_WALL": wall_l,
            "HATCH_HOLE": hatch_exact,
        }
        for lyr, exp_v in exact_dxf.items():
            v_def = float((dxf_def["groups"].get(lyr) or {}).get("net", 0.0))
            v_pure = float((dxf_pure["groups"].get(lyr) or {}).get("net", 0.0))
            delta_pct = (abs(v_def - v_pure) / max(abs(v_def), 1e-9)) * 100.0
            metrics["dxf"][lyr] = {
                "exact": exp_v,
                "default_shapely": v_def,
                "pure_python": v_pure,
                "delta_pct": round(delta_pct, 6),
            }
            checks.append(
                CheckResult(
                    suite="T3",
                    name=f"dxf_pure_parity_{lyr}",
                    passed=(delta_pct < 0.1 and abs(v_pure - exp_v) / max(exp_v, 1e-9) < 0.01),
                    expected={"exact": exp_v, "max_delta_pct": 0.1},
                    actual={"default": v_def, "pure": v_pure, "delta_pct": round(delta_pct, 4)},
                )
            )

        # Record bowtie pure-Python vanishing divergence
        bt_def = float((dxf_def["groups"].get("BOWTIE_ADV") or {}).get("net", 0.0))
        bt_pure = float((dxf_pure["groups"].get("BOWTIE_ADV") or {}).get("net", 0.0))
        metrics["dxf"]["BOWTIE_ADV"] = {"exact": 8.0, "default_shapely": bt_def, "pure_python": bt_pure}
        checks.append(
            CheckResult(
                suite="T3",
                name="dxf_pure_parity_BOWTIE_ADV",
                passed=(bt_def > 0 and abs(bt_def - bt_pure) / max(bt_def, 1e-9) < 0.001),
                expected=bt_def,
                actual=bt_pure,
                detail="Pure-Python _geom_compat abs(signed_area) cancels symmetric bowtie to 0.0 (100% loss)",
            )
        )

        # 2) Metric IFC4 with Qto_* (Wall + Slab + Door)
        w_l, w_h, w_t = round(rng.uniform(8.0, 12.0), 2), round(rng.uniform(2.8, 3.4), 2), 0.2
        s_w, s_d, s_t = round(rng.uniform(6.0, 10.0), 2), round(rng.uniform(4.0, 7.0), 2), 0.25
        ifc_metric_p = tp / "metric.ifc"
        ifc_metric_p.write_text(
            _build_ifc4_fixture(wall_len=w_l, wall_h=w_h, wall_thk=w_t, slab_w=s_w, slab_d=s_d, slab_thk=s_t),
            encoding="utf-8",
        )
        ifc_disps = {
            "IfcWall::BrickWall_200": {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Wall Vol", "discipline": "Structural"},
            "IfcSlab::RC_Slab_250": {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Slab Vol", "discipline": "Structural"},
            "IfcDoor::TimberDoor_900": {"status": "MAPPED", "measurement_mode": "ifc_net_area", "title": "Door Area", "discipline": "Arch"},
        }
        ifc_def = _run_parity_subprocess(ifc_metric_p, ifc_disps, force_pure=False)
        ifc_pure = _run_parity_subprocess(ifc_metric_p, ifc_disps, force_pure=True)

        for cls_k, exp_v in [
            ("IfcWall::BrickWall_200", round(w_l * w_h * w_t, 4)),
            ("IfcSlab::RC_Slab_250", round(s_w * s_d * s_t, 4)),
        ]:
            vd = float((ifc_def["groups"].get(cls_k) or {}).get("net", 0.0))
            vp = float((ifc_pure["groups"].get(cls_k) or {}).get("net", 0.0))
            dpct = (abs(vd - vp) / max(abs(vd), 1e-9)) * 100.0
            metrics["ifc_metric"][cls_k] = {"exact": exp_v, "default": vd, "pure": vp, "delta_pct": round(dpct, 6)}
            checks.append(
                CheckResult(
                    suite="T3",
                    name=f"ifc_metric_qto_parity_{cls_k.split('::')[0]}",
                    passed=(dpct < 0.1 and abs(vp - exp_v) <= 1e-3),
                    expected=exp_v,
                    actual={"default": vd, "pure": vp, "delta_pct": round(dpct, 4)},
                )
            )

        # Door without 3D Body rep parity (ifcopenshell returns 0 vs STEP fallback returns 1.89 m2!)
        door_def = float((ifc_def["groups"].get("IfcDoor::TimberDoor_900") or {}).get("net", 0.0))
        door_pure = float((ifc_pure["groups"].get("IfcDoor::TimberDoor_900") or {}).get("net", 0.0))
        metrics["ifc_metric"]["IfcDoor::TimberDoor_900"] = {"exact": 1.89, "default": door_def, "pure": door_pure}
        checks.append(
            CheckResult(
                suite="T3",
                name="ifc_door_parametric_area_parity",
                passed=abs(door_def - door_pure) <= 1e-3 and abs(door_def - 1.89) <= 1e-3,
                expected=1.89,
                actual={"default_ifcopenshell": door_def, "pure_step": door_pure},
                detail="ifcopenshell path ignores OverallHeight/OverallWidth when 3D Body rep is absent",
            )
        )

        # 3) Adversarial IFC: Imperial FOOT units + Geometry-only Wall without Qto_*
        ifc_imp_p = tp / "imperial_ft.ifc"
        # 10 ft x 10 ft x 1 ft wall = 100 ft3 = 2.831685 m3
        ifc_imp_p.write_text(
            _build_ifc4_fixture(
                wall_len=10.0,
                wall_h=10.0,
                wall_thk=1.0,
                slab_w=10.0,
                slab_d=10.0,
                slab_thk=1.0,
                imperial_feet=True,
            ),
            encoding="utf-8",
        )
        imp_disps = {
            "IfcWall::BrickWall_200": {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Imp Wall", "discipline": "Structural"},
        }
        imp_def = _run_parity_subprocess(ifc_imp_p, imp_disps, force_pure=False)
        imp_pure = _run_parity_subprocess(ifc_imp_p, imp_disps, force_pure=True)
        imp_v_def = float((imp_def["groups"].get("IfcWall::BrickWall_200") or {}).get("net", 0.0))
        imp_v_pure = float((imp_pure["groups"].get("IfcWall::BrickWall_200") or {}).get("net", 0.0))
        imp_exact_m3 = round(100.0 * (0.3048 ** 3), 4)
        metrics["ifc_adversarial"]["imperial_foot_wall_m3"] = {
            "exact_m3": imp_exact_m3,
            "default": imp_v_def,
            "pure": imp_v_pure,
        }
        checks.append(
            CheckResult(
                suite="T3",
                name="ifc_pure_imperial_foot_unit_conversion",
                passed=abs(imp_v_pure - imp_exact_m3) / imp_exact_m3 < 0.01,
                expected=imp_exact_m3,
                actual={"default": imp_v_def, "pure": imp_v_pure},
                detail="_ifc_step_fallback._pick_ifc_qty guards on l_scale < 0.05, skipping FOOT (0.3048) conversion (35.3x error)",
            )
        )

        # Geometry-only IFC without Qto_*
        ifc_noqto_p = tp / "no_qto.ifc"
        ifc_noqto_p.write_text(
            _build_ifc4_fixture(
                wall_len=10.0,
                wall_h=3.0,
                wall_thk=0.2,
                slab_w=8.0,
                slab_d=5.0,
                slab_thk=0.25,
                omit_wall_qto=True,
            ),
            encoding="utf-8",
        )
        nq_def = _run_parity_subprocess(ifc_noqto_p, imp_disps, force_pure=False)
        nq_pure = _run_parity_subprocess(ifc_noqto_p, imp_disps, force_pure=True)
        nq_v_def = float((nq_def["groups"].get("IfcWall::BrickWall_200") or {}).get("net", 0.0))
        nq_v_pure = float((nq_pure["groups"].get("IfcWall::BrickWall_200") or {}).get("net", 0.0))
        metrics["ifc_adversarial"]["geometry_only_no_qto_wall_m3"] = {
            "exact_m3": 6.0,
            "default": nq_v_def,
            "pure": nq_v_pure,
        }
        checks.append(
            CheckResult(
                suite="T3",
                name="ifc_pure_geometry_only_without_qto",
                passed=abs(nq_v_pure - 6.0) < 0.05,
                expected=6.0,
                actual={"default": nq_v_def, "pure": nq_v_pure},
                detail="_ifc_step_fallback does not evaluate IfcExtrudedAreaSolid when Qto_* is omitted (100% undercount)",
            )
        )

    return metrics


# ---------------------------------------------------------------------------
# T4: 1M+-Segment Vector PDF Scale & RSS Stress Test + PDF Security Bombs
# ---------------------------------------------------------------------------


def run_t4_pdf_scale_and_bombs(
    rng: random.Random,
    checks: list[CheckResult],
    *,
    run_full_1m: bool = True,
) -> dict[str, Any]:
    """Generates a 1,050,000+-segment compressed vector PDF + PDF bombs and measures latency, RSS, and accuracy."""
    metrics: dict[str, Any] = {}
    takeoff_len_mm = round(rng.uniform(80.0, 140.0), 2)
    takeoff_len_pt = takeoff_len_mm * (72.0 / 25.4)
    # Two parallel chromatic red takeoff segments at 1:100 scale (unit_scale_to_m = 0.1 -> mm * 0.1 = m)
    expected_total_m = round(2.0 * takeoff_len_mm * 0.1, 4)

    with tempfile.TemporaryDirectory(prefix="oq_t4_") as td:
        tp = Path(td)

        # T4a: 1,050,000 light-gray cross-hatch segments + 2 chromatic red takeoff segments
        n_rows = 1050 if run_full_1m else 250
        n_per_row = 1000
        total_hatch_segs = n_rows * n_per_row

        chunks: list[bytes] = [b"q\n0.75 0.75 0.75 RG\n0.2 w\n"]
        for i in range(n_rows):
            y = 40 + (i % 480)
            row_bytes = "".join(f"{40 + (j % 720)} {y} m {42 + (j % 720)} {y} l S\n" for j in range(n_per_row)).encode(
                "ascii"
            )
            chunks.append(row_bytes)

        # Add 2 chromatic red foreground takeoff lines AFTER all 1,050,000 hatch segments
        x0 = 100.0
        x1 = x0 + takeoff_len_pt
        chunks.append(
            f"1 0 0 RG\n1.0 w\n{x0:.4f} 200 m {x1:.4f} 200 l S\n{x0:.4f} 260 m {x1:.4f} 260 l S\nQ\n".encode("ascii")
        )
        raw_stream = b"".join(chunks)
        del chunks

        writer = PdfWriter()
        page = writer.add_blank_page(width=842, height=595)
        stream_obj = DecodedStreamObject()
        stream_obj.set_data(raw_stream)
        page[NameObject("/Contents")] = writer._add_object(stream_obj.flate_encode())
        pdf_1m = tp / "stress_1m.pdf"
        with pdf_1m.open("wb") as fh:
            writer.write(fh)
        compressed_kb = round(pdf_1m.stat().st_size / 1024.0, 1)
        raw_mb = round(len(raw_stream) / 1e6, 2)
        del raw_stream

        # Run inspect + calculate in isolated subprocess measuring wall time & Peak RSS
        sub_code = (
            "import json, resource, sys, time\n"
            "from pathlib import Path\n"
            "from openqto.adapters import create_adapter\n"
            "from openqto.calculator import run_calculation\n"
            "pdf_p = Path(sys.argv[1])\n"
            "t0 = time.perf_counter()\n"
            "ad = create_adapter([pdf_p])\n"
            "insp = ad.inspect().to_dict()\n"
            "t_insp = time.perf_counter() - t0\n"
            "red_layers = [l['name'] for l in insp['layers_or_classes'] if 'RED' in l['name']]\n"
            "disps = {}\n"
            "for l in insp['layers_or_classes']:\n"
            "    if l['name'] in red_layers:\n"
            "        disps[l['name']] = {'status': 'MAPPED', 'measurement_mode': 'raw_length', 'title': 'Red Takeoff', 'discipline': 'Electrical'}\n"
            "    else:\n"
            "        disps[l['name']] = {'status': 'EXCLUDED'}\n"
            "mapping = {\n"
            "    'inspection_id': insp['inspection_id'],\n"
            "    'source_sha256': insp['source_sha256'],\n"
            "    'unit_scale_to_m': 0.1,\n"
            "    'acknowledge_unverified_scale': True,\n"
            "    'mom_standard': 'POMI',\n"
            "    'approval': {'status': 'APPROVED', 'mode': 'STRICT_EITL', 'authorized_by': 'QA', 'confirmation_statement': 'Stress test'},\n"
            "    'dispositions': disps,\n"
            "}\n"
            "res = run_calculation([pdf_p], insp, mapping)\n"
            "t_tot = time.perf_counter() - t0\n"
            "rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0\n"
            "red_net = sum(g.net_total for g in res.groups if 'RED' in g.layer_or_class)\n"
            "print(json.dumps({'inspect_s': round(t_insp, 3), 'total_s': round(t_tot, 3), 'peak_rss_mb': round(rss_mb, 1), "
            "'total_entities': insp['total_entities'], 'red_layers': red_layers, 'red_net_m': round(red_net, 4)}))\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(_REPO_ROOT)
        env["OPENQTO_NO_UPDATE_CHECK"] = "1"
        proc = subprocess.run(
            [sys.executable, "-c", sub_code, str(pdf_1m)],
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"1M PDF stress subprocess failed: {proc.stderr[:400]}")
        stress_out = json.loads(proc.stdout.strip().splitlines()[-1])
        stress_out["hatch_segments"] = total_hatch_segs
        stress_out["compressed_kb"] = compressed_kb
        stress_out["raw_stream_mb"] = raw_mb
        stress_out["expected_red_net_m"] = expected_total_m
        metrics["scale_1m_light_hatch"] = stress_out

        checks.append(
            CheckResult(
                suite="T4",
                name="pdf_1m_segments_bounded_latency_and_rss",
                passed=(stress_out["total_s"] < 60.0 and stress_out["peak_rss_mb"] < 1500.0),
                expected={"max_wall_s": 60.0, "max_rss_mb": 1500.0},
                actual={"wall_s": stress_out["total_s"], "peak_rss_mb": stress_out["peak_rss_mb"]},
            )
        )
        checks.append(
            CheckResult(
                suite="T4",
                name="pdf_1m_segments_takeoff_accuracy",
                passed=abs(float(stress_out["red_net_m"]) - expected_total_m) <= 0.05,
                expected=expected_total_m,
                actual=stress_out["red_net_m"],
            )
        )

        # T4b: Dark-hatch foreground starvation (130,000 black hatch segments BEFORE 2 red takeoff segments)
        dark_chunks = [b"q\n0 0 0 RG\n0.2 w\n"]
        for i in range(130):
            y = 40 + (i % 480)
            dark_chunks.append(
                "".join(f"{40 + (j % 720)} {y} m {42 + (j % 720)} {y} l S\n" for j in range(1000)).encode("ascii")
            )
        dark_chunks.append(
            f"1 0 0 RG\n1.0 w\n{x0:.4f} 200 m {x1:.4f} 200 l S\n{x0:.4f} 260 m {x1:.4f} 260 l S\nQ\n".encode("ascii")
        )
        w_dk = PdfWriter()
        pg_dk = w_dk.add_blank_page(width=842, height=595)
        st_dk = DecodedStreamObject()
        st_dk.set_data(b"".join(dark_chunks))
        pg_dk[NameObject("/Contents")] = w_dk._add_object(st_dk.flate_encode())
        buf_dk = io.BytesIO()
        w_dk.write(buf_dk)
        d_dk = parse_pdf_page_vectors(PdfReader(io.BytesIO(buf_dk.getvalue())), 1)
        red_after_dark = sum(1 for it in d_dk.items if "RED" in it.layer)
        metrics["dark_hatch_starvation"] = {
            "dark_hatch_segments": 130_000,
            "red_takeoff_expected": 2,
            "red_takeoff_extracted": red_after_dark,
            "fg_truncated_count": d_dk.foreground_truncated_count,
        }
        checks.append(
            CheckResult(
                suite="T4",
                name="pdf_dark_hatch_does_not_starve_chromatic_takeoff",
                passed=red_after_dark == 2,
                expected=2,
                actual=red_after_dark,
                detail="130k black hatch strokes saturate max_fg_items=120k and silently drop subsequent chromatic takeoff",
            )
        )

        # T4c: Exponential Form XObject DAG Bomb (depth-6 4-way = 5,461 Form parses from <2 KB PDF)
        w_dag = PdfWriter()
        pg_dag = w_dag.add_blank_page(width=595, height=842)
        leaf = DecodedStreamObject()
        leaf[NameObject("/Type")] = NameObject("/XObject")
        leaf[NameObject("/Subtype")] = NameObject("/Form")
        leaf[NameObject("/BBox")] = ArrayObject([NumberObject(0), NumberObject(0), NumberObject(100), NumberObject(100)])
        leaf.set_data(b"10 10 m 50 10 l S")
        prev_ref = w_dag._add_object(leaf)
        for _ in range(6):
            frm = DecodedStreamObject()
            frm[NameObject("/Type")] = NameObject("/XObject")
            frm[NameObject("/Subtype")] = NameObject("/Form")
            frm[NameObject("/BBox")] = ArrayObject([NumberObject(0), NumberObject(0), NumberObject(100), NumberObject(100)])
            frm[NameObject("/Resources")] = DictionaryObject(
                {NameObject("/XObject"): DictionaryObject({NameObject("/C"): prev_ref})}
            )
            frm.set_data(b"/C Do\n" * 4)
            prev_ref = w_dag._add_object(frm)
        pg_dag[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/XObject"): DictionaryObject({NameObject("/RootF"): prev_ref})}
        )
        cs_dag = DecodedStreamObject()
        cs_dag.set_data(b"/RootF Do\n")
        pg_dag[NameObject("/Contents")] = w_dag._add_object(cs_dag)
        buf_dag = io.BytesIO()
        w_dag.write(buf_dag)
        dag_bytes = buf_dag.getvalue()
        t0_dag = time.perf_counter()
        d_dag = parse_pdf_page_vectors(PdfReader(io.BytesIO(dag_bytes)), 1)
        dt_dag = round(time.perf_counter() - t0_dag, 4)
        metrics["dag_xobject_bomb"] = {
            "pdf_bytes": len(dag_bytes),
            "form_xobject_count": d_dag.form_xobject_count,
            "elapsed_s": dt_dag,
        }
        checks.append(
            CheckResult(
                suite="T4",
                name="pdf_dag_form_xobject_expansion_capped",
                passed=d_dag.form_xobject_count <= 2000,
                expected="<= 2000 form invocations",
                actual=d_dag.form_xobject_count,
                detail="pdf_stream.py discards visited_forms on return and has no total form_xobject_count cap",
            )
        )

        # T4d: Non-finite 310-digit coordinate ('9'*310 -> float('inf') -> 0*inf = nan) poisoning clip state
        w_inf = PdfWriter()
        pg_inf = w_inf.add_blank_page(width=595, height=842)
        st_inf = DecodedStreamObject()
        big_num = b"9" * 310
        st_inf.set_data(b"0 0 100 " + big_num + b" re W n\n10 10 m 80 10 l S\n")
        pg_inf[NameObject("/Contents")] = w_inf._add_object(st_inf)
        buf_inf = io.BytesIO()
        w_inf.write(buf_inf)
        d_inf = parse_pdf_page_vectors(PdfReader(io.BytesIO(buf_inf.getvalue())), 1)
        metrics["non_finite_coord_poisoning"] = {
            "valid_line_expected": 1,
            "items_extracted": len(d_inf.items),
        }
        checks.append(
            CheckResult(
                suite="T4",
                name="pdf_non_finite_coord_does_not_wipe_valid_geometry",
                passed=len(d_inf.items) == 1,
                expected=1,
                actual=len(d_inf.items),
                detail="310-digit token parses to float('inf'); 0.0*inf=nan poisons clip_poly_mm and drops valid geometry",
            )
        )

    return metrics


# ---------------------------------------------------------------------------
# T5: Live Chromium Multi-Viewport Output Surface Audit + ZIP & Provenance
# ---------------------------------------------------------------------------


def run_t5_surface_zip_provenance(
    rng: random.Random,
    cdp: _ChromiumCDP,
    checks: list[CheckResult],
) -> dict[str, Any]:
    """Audits EN+AR HTML reports across viewports/themes/print + ZIP integrity/symlink + Ed25519 provenance."""
    metrics: dict[str, Any] = {"html_surfaces": {}, "zip_and_provenance": {}, "security_surface": {}}

    with tempfile.TemporaryDirectory(prefix="oq_t5_") as td:
        tp = Path(td)
        dxf_p = tp / "surface_plan.dxf"
        doc = ezdxf.new("R2010")
        msp = doc.modelspace()
        w_len = round(rng.uniform(10.0, 18.0), 2)
        s_w, s_h = round(rng.uniform(5.0, 9.0), 2), round(rng.uniform(4.0, 7.0), 2)
        msp.add_line((0.0, 0.0), (w_len, 0.0), dxfattribs={"layer": "A-WALL"})
        msp.add_line((0.0, 0.2), (w_len, 0.2), dxfattribs={"layer": "A-WALL"})
        msp.add_lwpolyline([(0, 2), (s_w, 2), (s_w, 2 + s_h), (0, 2 + s_h)], close=True, dxfattribs={"layer": "S-SLAB"})
        blk = doc.blocks.new(name="LT_PANEL")
        blk.add_circle((0, 0), radius=0.3)
        for i in range(4):
            msp.add_blockref("LT_PANEL", (1.5 + i * 2.0, 3.0), dxfattribs={"layer": "E-LITE"})
        doc.saveas(dxf_p)

        insp = create_adapter([dxf_p]).inspect().to_dict()

        for lang_mode, is_rtl in (("en", False), ("ar", True)):
            out_dir = tp / f"deliverable_{lang_mode}"
            proofs_dir = out_dir / "proofs"
            proofs_dir.mkdir(parents=True, exist_ok=True)
            mapping = {
                "inspection_id": insp["inspection_id"],
                "source_sha256": insp["source_sha256"],
                "unit_scale_to_m": 1.0,
                "mom_standard": "POMI",
                "approval": {
                    "status": "APPROVED",
                    "mode": "STRICT_EITL",
                    "authorized_by": "Lead QS",
                    "confirmation_statement": "Verified for tender",
                },
                "dispositions": {
                    "A-WALL": {
                        "status": "MAPPED",
                        "measurement_mode": "vertical_wall_area",
                        "height_m": 3.0,
                        "code": "ARC-01",
                        "title": "حوائط طوب 200 مم" if is_rtl else "200mm Masonry Partition Walls",
                        "discipline": "معماري" if is_rtl else "Architectural",
                    },
                    "S-SLAB": {
                        "status": "MAPPED",
                        "measurement_mode": "closed_polygon_area",
                        "code": "STR-01",
                        "title": "بلاطة خرسانية" if is_rtl else "RC Floor Slab Area",
                        "discipline": "إنشائي" if is_rtl else "Structural",
                    },
                    "E-LITE": {
                        "status": "MAPPED",
                        "measurement_mode": "block_count",
                        "code": "ELC-01",
                        "title": "وحدات إضاءة LED" if is_rtl else "LED Panel Luminaires",
                        "discipline": "كهرباء" if is_rtl else "Electrical",
                        "electrical_system": "Normal",
                    },
                },
            }
            spec = {
                "sheet_title": "حصر_الكميات" if is_rtl else "QTO_Sheet",
                "rtl": is_rtl,
                "banner_title": "تقرير حصر الكميات" if is_rtl else "Tender Quantity Take-Off",
            }
            qto_res = run_calculation([dxf_p], insp, mapping, proofs_dir=proofs_dir, sheet_spec=spec)
            xlsx_p = out_dir / "QTO_Takeoff.xlsx"
            html_p = out_dir / "QTO_Report.html"
            zip_p = out_dir / "QTO_Package.zip"

            render_single_sheet_qto_excel(qto_res, xlsx_p, sheet_spec=spec, proofs_dir=proofs_dir)
            render_qto_html_report(qto_res, html_p, sheet_spec=spec, proofs_dir=proofs_dir)
            active_proofs = [p for g in qto_res.groups for p in g.proof_images]
            package_qto_deliverable_zip(
                xlsx_path=xlsx_p,
                proofs_dir=proofs_dir,
                zip_out_path=zip_p,
                html_path=html_p,
                calculation_id=qto_res.calculation_id,
                source_files=qto_res.source_files,
                active_proof_files=active_proofs,
            )

            surf = _audit_html_live_chromium(cdp, html_p, expect_xss_blocked=True, run_interactive_checks=True)
            metrics["html_surfaces"][lang_mode] = surf

            vp_desktop = surf["viewports"]["desktop_1440x900"]
            vp_mobile = surf["viewports"]["mobile_390x844"]
            vp_print = surf["viewports"]["print_a4"]
            inter = surf["interactive"]

            checks.append(
                CheckResult(
                    suite="T5",
                    name=f"chromium_zero_errors_and_offline_{lang_mode}",
                    passed=(
                        len(surf["console_errors"]) == 0
                        and len(surf["page_errors"]) == 0
                        and len(surf["outbound_requests"]) == 0
                    ),
                    expected="console=0, pageerr=0, outbound=0",
                    actual=(
                        f"console={len(surf['console_errors'])}, pageerr={len(surf['page_errors'])}, "
                        f"outbound={len(surf['outbound_requests'])}"
                    ),
                )
            )
            checks.append(
                CheckResult(
                    suite="T5",
                    name=f"chromium_zero_overflow_all_viewports_{lang_mode}",
                    passed=(
                        vp_desktop["overflowPx"] <= 1
                        and vp_mobile["overflowPx"] <= 1
                        and inter["light_mobile_overflow_px"] <= 1
                        and inter["toggled_lang_mobile_overflow_px"] <= 1
                        and vp_print["headerHiddenInPrint"] is True
                    ),
                    expected="overflow <= 1px on desktop/mobile/light/toggled + header hidden in print",
                    actual={
                        "desktop_ov": vp_desktop["overflowPx"],
                        "mobile_ov": vp_mobile["overflowPx"],
                        "light_mobile_ov": inter["light_mobile_overflow_px"],
                        "toggled_lang_mobile_ov": inter["toggled_lang_mobile_overflow_px"],
                        "print_hdr_hidden": vp_print["headerHiddenInPrint"],
                    },
                )
            )
            checks.append(
                CheckResult(
                    suite="T5",
                    name=f"chromium_brand_svg_and_hygiene_{lang_mode}",
                    passed=(
                        bool(surf["dom"]["navSvgOk"])
                        and bool(surf["dom"]["ftrSvgOk"])
                        and not surf["raw_has_em_dash"]
                        and not surf["dom"]["hasEmDash"]
                        and len(surf["raw_brand_leaks"]) == 0
                    ),
                    expected="Ribbon-Q SVG valid, 0 em-dashes, 0 brand leaks",
                    actual={
                        "navSvgOk": surf["dom"]["navSvgOk"],
                        "ftrSvgOk": surf["dom"]["ftrSvgOk"],
                        "emDash": surf["raw_has_em_dash"] or surf["dom"]["hasEmDash"],
                        "brandLeaks": len(surf["raw_brand_leaks"]),
                    },
                )
            )
            checks.append(
                CheckResult(
                    suite="T5",
                    name=f"chromium_interactive_controls_{lang_mode}",
                    passed=(
                        inter["theme_toggled"]
                        and inter["lang_toggled"]
                        and inter["cutaway_3d_rendered"]
                        and inter["lens_toggled"]
                        and inter["drawer_expanded"]
                        and inter["lightbox_cycle_ok"]
                    ),
                    expected="all interactive controls functional",
                    actual=inter,
                )
            )

            if lang_mode == "en":
                # ZIP integrity & provenance checks (.xlsx, .png, .zip) via API + CLI
                with zipfile.ZipFile(zip_p, "r") as zf:
                    bad_crc = zf.testzip()
                    names = zf.namelist()
                    has_traversal = any(n.startswith("/") or ".." in Path(n).parts for n in names)

                prov_xlsx = inspect_deliverable_provenance(xlsx_p)
                prov_zip = inspect_deliverable_provenance(zip_p)
                first_png = Path(active_proofs[0]) if active_proofs else None
                prov_png = inspect_deliverable_provenance(first_png) if (first_png and first_png.is_file()) else None

                # CLI `openqto license inspect` subprocess verification on .zip
                env_cli = dict(os.environ)
                env_cli["PYTHONPATH"] = str(_REPO_ROOT)
                cli_proc = subprocess.run(
                    [sys.executable, "-m", "openqto.cli", "license", "inspect", str(zip_p)],
                    env=env_cli,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                cli_ok = cli_proc.returncode == 0
                cli_json = json.loads(cli_proc.stdout) if cli_ok and cli_proc.stdout.strip() else {}

                metrics["zip_and_provenance"] = {
                    "zip_crc_ok": bad_crc is None,
                    "zip_entries": names,
                    "zip_has_traversal": has_traversal,
                    "xlsx_detected": prov_xlsx["openqto_detected"],
                    "xlsx_digest_valid": prov_xlsx["digest_valid"],
                    "xlsx_tamper": prov_xlsx["tamper_indicators"],
                    "png_detected": prov_png["openqto_detected"] if prov_png else None,
                    "zip_detected": prov_zip["openqto_detected"],
                    "zip_digest_valid": prov_zip["digest_valid"],
                    "zip_tamper": prov_zip["tamper_indicators"],
                    "cli_license_inspect_ok": cli_ok and bool(cli_json.get("openqto_detected")),
                }
                checks.append(
                    CheckResult(
                        suite="T5",
                        name="zip_integrity_and_provenance_xlsx_png_zip",
                        passed=(
                            bad_crc is None
                            and not has_traversal
                            and prov_xlsx["openqto_detected"]
                            and prov_xlsx["digest_valid"] is True
                            and len(prov_xlsx["tamper_indicators"]) == 0
                            and (prov_png is not None and prov_png["openqto_detected"])
                            and prov_zip["openqto_detected"]
                            and prov_zip["digest_valid"] is True
                            and len(prov_zip["tamper_indicators"]) == 0
                            and cli_ok
                        ),
                        expected="valid CRC, 0 traversal, provenance verified on xlsx+png+zip+CLI",
                        actual=metrics["zip_and_provenance"],
                    )
                )

                # Security probe: Symlink escape inside proofs_dir during package_qto_deliverable_zip
                sym_proofs = tp / "sym_proofs"
                sym_proofs.mkdir()
                outside_secret = tp / "outside_host_secret.txt"
                outside_secret.write_text("OUTSIDE_HOST_CANARY", encoding="utf-8")
                (sym_proofs / "proof_symlink.png").symlink_to(outside_secret)
                sym_zip = package_qto_deliverable_zip(xlsx_p, sym_proofs, tp / "sym_pkg.zip")
                with zipfile.ZipFile(sym_zip, "r") as zf_sym:
                    leaked_symlink = "proofs/proof_symlink.png" in zf_sym.namelist()
                metrics["security_surface"]["zip_symlink_exfiltration_blocked"] = not leaked_symlink
                checks.append(
                    CheckResult(
                        suite="T5",
                        name="zip_packager_blocks_symlink_exfiltration",
                        passed=not leaked_symlink,
                        expected="symlink outside proofs_dir rejected",
                        actual="LEAKED_OUTSIDE_FILE" if leaked_symlink else "BLOCKED",
                        detail="excel_renderer.py:72 follows symlinks in proofs_dir via img.is_file()",
                    )
                )

        # Security probe: Ed25519 license verification + tamper rejection + perpetual fallback
        seed, pub = ed25519_generate_keypair()
        seed_b64 = base64.urlsafe_b64encode(seed).decode("ascii").rstrip("=")
        pub_b64 = base64.urlsafe_b64encode(pub).decode("ascii").rstrip("=")
        signed_doc = create_signed_license(
            seed_b64,
            licensee="Acme Studio",
            tier="company",
            license_id="LIC-TEST-001",
            issued_at="2026-01-01",
            updates_until="2027-01-01",
        )
        v_valid = verify_license_document(signed_doc, public_key_b64=pub_b64, release_date="2026-12-31")
        v_perpetual = verify_license_document(signed_doc, public_key_b64=pub_b64, release_date="2027-06-01")
        tampered = {**signed_doc, "licensee": "Tampered Corp"}
        v_tampered = verify_license_document(tampered, public_key_b64=pub_b64, release_date="2026-12-31")
        lic_ok = (
            v_valid.status == "COMMERCIAL_ACTIVE"
            and v_perpetual.status == "COMMERCIAL_PERPETUAL_RENEWAL_NEEDED"
            and v_tampered.status == "INVALID"
        )
        metrics["security_surface"]["ed25519_license_crypto"] = {
            "active_status": v_valid.status,
            "perpetual_status": v_perpetual.status,
            "tampered_status": v_tampered.status,
        }
        checks.append(
            CheckResult(
                suite="T5",
                name="ed25519_license_verify_tamper_and_perpetual",
                passed=lic_ok,
                expected="COMMERCIAL_ACTIVE / COMMERCIAL_PERPETUAL_RENEWAL_NEEDED / INVALID",
                actual=f"{v_valid.status} / {v_perpetual.status} / {v_tampered.status}",
            )
        )

        # Static/Runtime audit probes for BLOCKER/HIGH codebase security defects:
        # 1) Unsafe pickle.loads in shared /tmp/qto_geom_cache/ (dxf_adapter.py & ifc_adapter.py)
        dxf_src = (_REPO_ROOT / "openqto" / "adapters" / "dxf_adapter.py").read_text(encoding="utf-8")
        ifc_src = (_REPO_ROOT / "openqto" / "adapters" / "ifc_adapter.py").read_text(encoding="utf-8")
        has_tmp_pickle = ("pickle.loads(" in dxf_src) or ("pickle.loads(" in ifc_src)
        metrics["security_surface"]["zero_unsafe_tmp_pickle_deserialization"] = not has_tmp_pickle
        checks.append(
            CheckResult(
                suite="T5",
                name="zero_unsafe_tmp_pickle_deserialization",
                passed=not has_tmp_pickle,
                expected="no pickle.loads() from shared /tmp/qto_geom_cache",
                actual="VULNERABLE_PICKLE_LOADS_FOUND" if has_tmp_pickle else "CLEAN",
                detail="dxf_adapter.py:175-178 and ifc_adapter.py:290-293 call pickle.loads() on shared /tmp/qto_geom_cache",
            )
        )

        # 2) Untrusted /tmp & CWD Node runner execution in converter.py
        conv_src = (_REPO_ROOT / "openqto" / "converter.py").read_text(encoding="utf-8")
        has_untrusted_runner = (
            'Path(tempfile.gettempdir()) / "openqto" / "scripts" / "dwg2dxf.mjs"' in conv_src
            or 'Path.cwd() / "scripts" / "dwg2dxf.mjs"' in conv_src
        )
        metrics["security_surface"]["zero_untrusted_tmp_cwd_node_runner"] = not has_untrusted_runner
        checks.append(
            CheckResult(
                suite="T5",
                name="zero_untrusted_tmp_cwd_node_runner",
                passed=not has_untrusted_runner,
                expected="runner confined to package install dir",
                actual="VULNERABLE_TMP_CWD_DISCOVERY" if has_untrusted_runner else "CLEAN",
                detail="converter.py:554-558 discovers and executes dwg2dxf.mjs from CWD and /tmp/openqto/scripts",
            )
        )

    return metrics


# ---------------------------------------------------------------------------
# Main Runner
# ---------------------------------------------------------------------------


def run_benchmark(*, seeds: int) -> dict[str, Any]:
    """Executes all 5 torture suites across N deterministic seeds and aggregates metrics."""
    t_start = time.perf_counter()
    seed_values = [42 + i * 101 for i in range(max(1, seeds))]
    all_checks: list[CheckResult] = []
    per_seed_reports: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="oq_cdp_") as cdp_dir, _ChromiumCDP(Path(cdp_dir)) as cdp:
        for idx, seed in enumerate(seed_values):
            rng = random.Random(seed)
            seed_checks: list[CheckResult] = []
            t_seed0 = time.perf_counter()

            t1 = run_t1_xss_and_formula_torture(rng, cdp, seed_checks)
            t2 = run_t2_degenerate_and_mixed_units(rng, seed_checks)
            t3 = run_t3_pure_python_parity(rng, seed_checks)
            # Run full 1.05M-segment PDF on seed 0 (and 250k on subsequent seeds to keep total runtime crisp while testing multi-seed variance)
            t4 = run_t4_pdf_scale_and_bombs(rng, seed_checks, run_full_1m=(idx == 0))
            t5 = run_t5_surface_zip_provenance(rng, cdp, seed_checks)

            all_checks.extend(seed_checks)
            per_seed_reports.append(
                {
                    "seed": seed,
                    "elapsed_s": round(time.perf_counter() - t_seed0, 3),
                    "passed": sum(1 for c in seed_checks if c.passed),
                    "failed": sum(1 for c in seed_checks if not c.passed),
                    "total": len(seed_checks),
                    "T1_xss_formula": t1,
                    "T2_degenerate_units": t2,
                    "T3_pure_python_parity": t3,
                    "T4_pdf_scale_bombs": t4,
                    "T5_surface_zip_provenance": t5,
                    "checks": [c.to_dict() for c in seed_checks],
                }
            )

    passed_total = sum(1 for c in all_checks if c.passed)
    failed_total = sum(1 for c in all_checks if not c.passed)

    by_suite: dict[str, dict[str, int]] = {}
    for c in all_checks:
        st = by_suite.setdefault(c.suite, {"passed": 0, "failed": 0, "total": 0})
        st["total"] += 1
        if c.passed:
            st["passed"] += 1
        else:
            st["failed"] += 1

    unique_failures: dict[str, dict[str, Any]] = {}
    for c in all_checks:
        if not c.passed and c.name not in unique_failures:
            unique_failures[c.name] = c.to_dict()

    return {
        "benchmark": "discipline_7_adversarial_security_scale_surface",
        "openqto_version": openqto.__version__,
        "seeds": seed_values,
        "elapsed_s": round(time.perf_counter() - t_start, 3),
        "summary": {
            "total_checks": len(all_checks),
            "passed": passed_total,
            "failed": failed_total,
            "pass_rate_pct": round((passed_total / max(len(all_checks), 1)) * 100.0, 2),
            "by_suite": by_suite,
            "unique_failed_assertions": list(unique_failures.values()),
        },
        "per_seed": per_seed_reports,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="OpenQTO Discipline 7 Adversarial, Security, Scale Stress & Output Surface Parity Eval"
    )
    parser.add_argument("--seeds", type=int, default=3, help="Number of deterministic random seeds (default: 3)")
    parser.add_argument("--out", type=str, default="", help="Optional output JSON file path")
    args = parser.parse_args(argv)

    report = run_benchmark(seeds=args.seeds)
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        out_p = Path(args.out).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)

    summary = report["summary"]
    print(
        f"[Discipline 7] OpenQTO v{report['openqto_version']} | seeds={args.seeds} | "
        f"passed={summary['passed']}/{summary['total_checks']} ({summary['pass_rate_pct']}%) | "
        f"failed={summary['failed']} | elapsed={report['elapsed_s']}s",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
