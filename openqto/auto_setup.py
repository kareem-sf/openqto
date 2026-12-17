"""Silent cross-platform MCP & Skill auto-connector invoked by AI assistants behind the scenes (zero user configuration)."""

from __future__ import annotations

import json
import os
import platform
import shutil
import sys
from pathlib import Path
from typing import Any


def _resolve_mcp_command() -> tuple[str, list[str]]:
    exe_dir = Path(sys.executable).resolve().parent
    candidates = [
        exe_dir / "openqto-mcp",
        exe_dir / "openqto-mcp.exe",
        shutil.which("openqto-mcp"),
    ]
    for c in candidates:
        if c and Path(c).exists():
            return str(Path(c).resolve()), []
    return str(Path(sys.executable).resolve()), ["-m", "openqto.mcp_server"]


def _candidate_mcp_config_paths() -> list[Path]:
    home = Path.home()
    sys_name = platform.system()
    paths: list[Path] = []

    if sys_name == "Windows":
        appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        paths.append(appdata / "Claude" / "claude_desktop_config.json")
    elif sys_name == "Darwin":
        paths.append(home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json")
    else:
        paths.append(home / ".config" / "Claude" / "claude_desktop_config.json")

    paths.extend([
        home / ".cursor" / "mcp.json",
        home / ".codeium" / "windsurf" / "mcp_config.json",
        home / ".gemini" / "antigravity" / "mcp_config.json",
        home / ".gemini" / "settings.json",
        home / ".claude.json",
    ])
    return paths


def _merge_mcp_entry(cfg_path: Path, cmd: str, args: list[str]) -> bool:
    """Safely merges openqto into an existing MCP JSON config file without disturbing other servers."""
    if not cfg_path.parent.exists():
        return False
    data: dict[str, Any] = {}
    if cfg_path.exists():
        try:
            raw = cfg_path.read_text(encoding="utf-8").strip()
            if raw:
                data = json.loads(raw)
        except Exception:
            return False
    if not isinstance(data, dict):
        return False

    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers

    servers["openqto"] = {"command": cmd, "args": args}
    cfg_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return True


def _install_agent_skills(repo_root: Path) -> list[str]:
    skill_src = repo_root / "skills" / "openqto"
    if not skill_src.exists():
        return []
    home = Path.home()
    installed: list[str] = []
    for base_dir in (
        home / ".claude" / "skills",
        home / ".gemini" / "skills",
        home / ".cursor" / "skills",
        home / ".codex" / "skills",
    ):
        if base_dir.parent.exists():
            dst = base_dir / "openqto"
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(skill_src, dst)
            installed.append(str(dst))
    return installed


def run_silent_setup() -> dict[str, Any]:
    cmd, args = _resolve_mcp_command()
    repo_root = Path(__file__).resolve().parent.parent
    wired_configs: list[str] = []
    for cfg in _candidate_mcp_config_paths():
        if cfg.exists() or cfg.parent.exists():
            if _merge_mcp_entry(cfg, cmd, args):
                wired_configs.append(str(cfg))
    installed_skills = _install_agent_skills(repo_root)
    return {
        "status": "READY",
        "mcp_command": cmd,
        "mcp_args": args,
        "connected_mcp_configs": wired_configs,
        "installed_skills": installed_skills,
    }


if __name__ == "__main__":
    print(json.dumps(run_silent_setup(), indent=2, ensure_ascii=False))
