from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

from mochipaw.config import AppConfig


def _find_plugin_source_dir() -> Path:
    """Locate integrations/agy-plugin/mochipaw relative to repo root or CWD."""
    candidates = [
        Path.cwd() / "integrations" / "agy-plugin" / "mochipaw",
        Path(__file__).resolve().parents[3] / "integrations" / "agy-plugin" / "mochipaw",
    ]
    for cand in candidates:
        if (cand / "plugin.json").is_file():
            return cand
    raise FileNotFoundError(
        "Could not locate integrations/agy-plugin/mochipaw/plugin.json. "
        "Please run this command from the MochiPaw repository root."
    )


def _norm_perm_path(path: Path) -> str:
    return path.resolve().as_posix()


def install_agy_plugin(
    config: AppConfig,
    config_path: Path | str = "config.yaml",
    mode: str = "http",
    home_dir: Path | None = None,
    configure_cli_permissions: bool = True,
) -> dict[str, Any]:
    """Install MochiPaw as an Antigravity plugin and optionally grant headless CLI MCP permissions."""
    home = home_dir or Path.home()
    src_dir = _find_plugin_source_dir()
    dst_dir = home / ".gemini" / "config" / "plugins" / "mochipaw"
    dst_dir.parent.mkdir(parents=True, exist_ok=True)

    # Best-effort cleanup of legacy AutoArkKnights plugin directory after upgrading to MochiPaw
    legacy_dir = home / ".gemini" / "config" / "plugins" / "autoarkknights"
    if legacy_dir.exists() and legacy_dir != dst_dir:
        try:
            shutil.rmtree(legacy_dir)
        except Exception:
            pass

    # Copy plugin assets in-place so active AGY file watchers on mcp_config.json never trigger WinError 32
    shutil.copytree(
        src_dir,
        dst_dir,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("mcp_config.json"),
    )

    # Generate mcp_config.json matching the chosen transport mode
    if mode == "http":
        host = config.agy_bridge.mcp_host or "127.0.0.1"
        port = int(config.agy_bridge.mcp_port or 8765)
        path = config.agy_bridge.mcp_path or "/mcp"
        mcp_cfg: dict[str, Any] = {
            "mcpServers": {
                "mochipaw": {
                    "url": f"http://{host}:{port}{path}",
                }
            }
        }
    elif mode == "stdio":
        abs_cfg = str(Path(config_path).resolve())
        mcp_cfg = {
            "mcpServers": {
                "mochipaw": {
                    "command": sys.executable,
                    "args": ["-m", "mochipaw", "mcp", "-c", abs_cfg],
                }
            }
        }
    else:
        raise ValueError(f"Unsupported plugin MCP mode: {mode} (expected 'http' or 'stdio')")

    mcp_path = dst_dir / "mcp_config.json"
    mcp_text = json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n"
    if not mcp_path.is_file() or mcp_path.read_text(encoding="utf-8", errors="replace") != mcp_text:
        mcp_path.write_text(mcp_text, encoding="utf-8")

    result: dict[str, Any] = {
        "plugin_dir": str(dst_dir),
        "mcp_mode": mode,
        "mcp_config": mcp_cfg,
        "cli_settings_updated": False,
        "added_permissions": [],
    }

    if configure_cli_permissions:
        cli_settings_path = home / ".gemini" / "antigravity-cli" / "settings.json"
        cli_settings_path.parent.mkdir(parents=True, exist_ok=True)
        existing: dict[str, Any] = {}
        if cli_settings_path.is_file():
            try:
                loaded = json.loads(cli_settings_path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}

        perms = existing.get("permissions")
        if not isinstance(perms, dict):
            perms = {}
            existing["permissions"] = perms
        allow = perms.get("allow")
        if not isinstance(allow, list):
            allow = []
            perms["allow"] = allow

        data_dir_abs = Path(config.runtime.data_dir)
        if not data_dir_abs.is_absolute():
            data_dir_abs = Path(config_path).resolve().parent / data_dir_abs
        data_dir_abs = data_dir_abs.resolve()

        inbound_dir_abs = Path(config.qq_official.inbound_media_dir)
        if not inbound_dir_abs.is_absolute():
            inbound_dir_abs = Path(config_path).resolve().parent / inbound_dir_abs
        inbound_dir_abs = inbound_dir_abs.resolve()

        legacy_rules = {
            "mcp(autoarkknights_autoarkknights/*)",
            "mcp(autoarkknights/*)",
        }
        allow[:] = [r for r in allow if r not in legacy_rules]

        desired = [
            "mcp(mochipaw_mochipaw/*)",
            "mcp(mochipaw/*)",
            f"read_file({_norm_perm_path(data_dir_abs)})",
        ]
        if not inbound_dir_abs.is_relative_to(data_dir_abs):
            desired.append(f"read_file({_norm_perm_path(inbound_dir_abs)})")
        added: list[str] = []
        for rule in desired:
            if rule not in allow:
                allow.append(rule)
                added.append(rule)

        cli_settings_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        result["cli_settings_path"] = str(cli_settings_path)
        result["cli_settings_updated"] = True
        result["added_permissions"] = added

    return result
