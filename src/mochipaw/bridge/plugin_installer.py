from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

from mochipaw.config import AppConfig, validate_mcp_server_name

_GENERIC_AGY_RULES_MD = (
    "# MochiPaw 通用操作守则\n\n"
    "你是运行在宿主机上的通用 Agent 助手，通过 MochiPaw 桥接服务与用户交互，并按需调用已挂载的本地或外部 MCP 工具。\n\n"
    "1. 在调用工具前可先用自然简短的话（10~25 字）告知用户正在处理，避免长时间无输出。\n"
    "2. 如需把图片发给用户，可调用 `qq_send_image(image_path=...)`；如需发送非图片文件（PDF/Markdown/TXT/ZIP 等），"
    "请先将文件写入 `data\\qq_outbox\\` 等允许目录，再调用 `qq_send_file(file_path=..., filename=..., caption=...)`。\n"
    "3. 严禁泄露 `.env`、`config.yaml`、私钥或任何敏感凭证；未经用户明确授权不得修改无关系统文件。\n"
)


def _is_arknights_plugin_enabled(config: AppConfig) -> bool:
    disabled = {n.strip().lower() for n in (config.plugins.disabled or []) if str(n).strip()}
    return bool(config.arknights.enabled and "arknights" not in disabled)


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
    if not _is_arknights_plugin_enabled(config):
        rules_path = dst_dir / "rules" / "AGENTS.md"
        rules_path.parent.mkdir(parents=True, exist_ok=True)
        if not rules_path.is_file() or rules_path.read_text(encoding="utf-8", errors="replace") != _GENERIC_AGY_RULES_MD:
            rules_path.write_text(_GENERIC_AGY_RULES_MD, encoding="utf-8")

    # Generate mcp_config.json matching the chosen transport mode
    if mode not in ("http", "stdio"):
        raise ValueError(f"Unsupported plugin MCP mode: {mode} (expected 'http' or 'stdio')")

    servers: dict[str, Any] = {}
    if config.acp_bridge.mcp_enabled:
        if mode == "http":
            host = config.acp_bridge.mcp_host or "127.0.0.1"
            port = int(config.acp_bridge.mcp_port or 8765)
            path = config.acp_bridge.mcp_path or "/mcp"
            builtin_entry: dict[str, Any] = {"url": f"http://{host}:{port}{path}"}
            tok = (config.acp_bridge.mcp_token or "").strip()
            if tok:
                builtin_entry["headers"] = {"Authorization": f"Bearer {tok}"}
            servers["mochipaw"] = builtin_entry
        else:
            abs_cfg = str(Path(config_path).resolve())
            servers["mochipaw"] = {
                "command": sys.executable,
                "args": ["-m", "mochipaw", "mcp", "-c", abs_cfg],
            }

    for raw_name, srv in (config.effective_external_mcp_servers() or {}).items():
        if not srv.enabled:
            continue
        name = validate_mcp_server_name(raw_name)
        transport = srv.effective_transport()
        if transport == "http" and srv.url.strip():
            entry: dict[str, Any] = {"url": srv.url.strip()}
            hdrs = dict(srv.headers or {})
            ext_tok = (srv.bearer_token or "").strip()
            if ext_tok and not any(k.lower() == "authorization" for k in hdrs):
                hdrs["Authorization"] = f"Bearer {ext_tok}"
            if hdrs:
                entry["headers"] = hdrs
            servers[name] = entry
        elif transport == "stdio" and srv.command.strip():
            entry = {"command": srv.command.strip(), "args": list(srv.args or [])}
            if srv.env:
                entry["env"] = dict(srv.env)
            if srv.cwd.strip():
                entry["cwd"] = srv.cwd.strip()
            servers[name] = entry

    mcp_cfg: dict[str, Any] = {"mcpServers": servers}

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

        desired: list[str] = []
        for server_name in servers:
            desired.append(f"mcp(mochipaw_{server_name}/*)")
            desired.append(f"mcp({server_name}/*)")
        desired.append(f"read_file({_norm_perm_path(data_dir_abs)})")
        if not inbound_dir_abs.is_relative_to(data_dir_abs):
            desired.append(f"read_file({_norm_perm_path(inbound_dir_abs)})")
        shared_raw = (config.runtime.shared_dir or "").strip()
        if shared_raw:
            shared_abs = Path(shared_raw)
            if not shared_abs.is_absolute():
                shared_abs = Path(config_path).resolve().parent / shared_abs
            shared_abs = shared_abs.resolve()
            if not shared_abs.is_relative_to(data_dir_abs):
                desired.append(f"read_file({_norm_perm_path(shared_abs)})")
        if config.game_hub.enabled:
            gh_shot_raw = (config.game_hub.screenshot_dir or "").strip()
            if gh_shot_raw:
                gh_shot_abs = Path(gh_shot_raw)
                if not gh_shot_abs.is_absolute():
                    gh_shot_abs = Path(config_path).resolve().parent / gh_shot_abs
                gh_shot_abs = gh_shot_abs.resolve()
                if not gh_shot_abs.is_relative_to(data_dir_abs):
                    desired.append(f"read_file({_norm_perm_path(gh_shot_abs)})")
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
