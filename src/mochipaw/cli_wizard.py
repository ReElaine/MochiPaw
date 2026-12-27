from __future__ import annotations

import os
import re
import secrets
from pathlib import Path
from typing import Any, Callable

from mochipaw.bridge.acp_runner import (
    resolve_agy_binary,
    resolve_codex_base_command,
    resolve_dsh_command,
)

_MUMU_MANAGER_CANDIDATES = (
    r"C:\Program Files\Netease\MuMu\nx_main\MuMuManager.exe",
    r"D:\Program Files\Netease\MuMu\nx_main\MuMuManager.exe",
    r"C:\Program Files\Netease\MuMuPlayer-12.0\shell\MuMuManager.exe",
    r"D:\Program Files\Netease\MuMuPlayer-12.0\shell\MuMuManager.exe",
)

_MUMU_MAIN_CANDIDATES = (
    r"C:\Program Files\Netease\MuMu\nx_main\MuMuNxMain.exe",
    r"D:\Program Files\Netease\MuMu\nx_main\MuMuNxMain.exe",
    r"C:\Program Files\Netease\MuMuPlayer-12.0\shell\MuMuPlayer.exe",
    r"D:\Program Files\Netease\MuMuPlayer-12.0\shell\MuMuPlayer.exe",
)

_MAA_DIR_CANDIDATES = (
    r"D:\MAA",
    r"C:\MAA",
    r"E:\MAA",
    r"D:\Program Files\MAA",
    r"C:\Program Files\MAA",
)


def _is_cli_found(resolved: str, raw: str) -> bool:
    return Path(resolved).is_file() or (resolved != raw and resolved.lower() != "cmd.exe")


def detect_host_environment() -> dict[str, Any]:
    """Auto-detect available Agent CLIs and optional Windows emulator/MAA paths."""
    agy_path = resolve_agy_binary("agy")
    agy_ok = _is_cli_found(agy_path, "agy")

    dsh_cmd = resolve_dsh_command("dsh")
    dsh_head = dsh_cmd[0] if dsh_cmd else "dsh"
    dsh_ok = _is_cli_found(dsh_head, "dsh")

    codex_cmd = resolve_codex_base_command("codex")
    codex_head = codex_cmd[0] if codex_cmd else "codex"
    codex_target = codex_cmd[2] if (len(codex_cmd) >= 3 and Path(codex_head).name.lower() == "cmd.exe") else codex_head
    codex_ok = _is_cli_found(codex_target, "codex")

    mumu_mgr = next((p for p in _MUMU_MANAGER_CANDIDATES if Path(p).is_file()), "")
    mumu_main = next((p for p in _MUMU_MAIN_CANDIDATES if Path(p).is_file()), "")
    maa_dir = next(
        (
            d
            for d in _MAA_DIR_CANDIDATES
            if (Path(d) / "MAA.exe").is_file() or (Path(d) / "MaaCore.dll").is_file()
        ),
        "",
    )
    adb_candidates: list[Path] = []
    if maa_dir:
        adb_candidates.append(Path(maa_dir) / "adb" / "platform-tools" / "adb.exe")
    if mumu_mgr:
        adb_candidates.append(Path(mumu_mgr).parent / "adb.exe")
    adb_path = next((str(p) for p in adb_candidates if p.is_file()), "")

    return {
        "backends": {
            "agy": {"found": agy_ok, "path": agy_path},
            "codex": {"found": codex_ok, "path": codex_target},
            "dsh": {"found": dsh_ok, "path": dsh_head},
        },
        "mumu_manager_path": mumu_mgr,
        "mumu_main_path": mumu_main,
        "maa_dir": maa_dir,
        "adb_path": adb_path,
    }


def _yaml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _upsert_env_file(env_path: Path, updates: dict[str, str]) -> None:
    """Safely update/append KEY=VALUE entries in a `.env` file without clobbering unrelated keys."""
    clean = {k: v for k, v in updates.items() if k and v}
    if not clean:
        return
    existing = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
    lines = existing.splitlines()
    seen: set[str] = set()
    out: list[str] = []
    for ln in lines:
        m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", ln)
        if m and m.group(1) in clean:
            key = m.group(1)
            out.append(f"{key}={clean[key]}")
            seen.add(key)
        else:
            out.append(ln)
    for key, val in clean.items():
        if key not in seen:
            out.append(f"{key}={val}")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(env_path, 0o600)
        except OSError:
            pass


def build_minimal_config_yaml(
    *,
    backend: str,
    mcp_token: str,
    allowed_openids: list[str],
    enable_arknights: bool,
    maa_dir: str = "",
    mumu_manager_path: str = "",
    mumu_main_path: str = "",
    adb_path: str = "",
) -> str:
    """Generate a concise, secure-by-default config.yaml suitable for first-time setup."""
    openids_yaml = (
        "[" + ", ".join(_yaml_quote(oid) for oid in allowed_openids) + "]"
        if allowed_openids
        else "[]"
    )
    lines = [
        "# MochiPaw 配置文件（由 `mochipaw init` 生成）",
        "# 敏感凭证建议放在同目录 `.env` 文件中通过 ${VAR:-} 注入，切勿提交到 Git。",
        "# 完整可选参数请参考 config.example.yaml。",
        "",
        "qq_official:",
        '  app_id: "${QQ_BOT_APP_ID:-}"',
        '  client_secret: "${QQ_BOT_CLIENT_SECRET:-}"',
        "  # 默认 Fail-Closed：留空会拦截陌生人并在首次私聊回复你的 openid",
        f"  allowed_openids: {openids_yaml}",
        '  markdown_mode: "auto"',
        "  streaming_enabled: true",
        "",
        "acp_bridge:",
        f"  backend: {_yaml_quote(backend)}",
        "  mcp_enabled: true",
        '  mcp_host: "127.0.0.1"',
        "  mcp_port: 8765",
        f"  mcp_token: {_yaml_quote(mcp_token)}",
        "  idle_timeout_seconds: -1",
        "  prewarm_on_startup: true",
        "",
        "arknights:",
        f"  enabled: {'true' if enable_arknights else 'false'}",
    ]
    if enable_arknights:
        if maa_dir:
            lines.append(f"  maa_dir: {_yaml_quote(maa_dir)}")
        lines.append('  scheduled_task_name: ""')
        lines.append("")
        lines.append("emulator:")
        if mumu_manager_path:
            lines.append(f"  mumu_manager_path: {_yaml_quote(mumu_manager_path)}")
        if mumu_main_path:
            lines.append(f"  mumu_main_path: {_yaml_quote(mumu_main_path)}")
        if adb_path:
            lines.append(f"  adb_path: {_yaml_quote(adb_path)}")
        lines.append('  adb_address: "127.0.0.1:16384"')

    lines.extend(
        [
            "",
            "runtime:",
            '  data_dir: "data"',
            '  log_level: "INFO"',
            "",
        ]
    )
    return "\n".join(lines)


def run_init_wizard(
    config_path: Path,
    *,
    force: bool = False,
    non_interactive: bool = False,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> int:
    """Interactive (or non-interactive) first-run configuration generator for `mochipaw init`."""
    if config_path.exists() and not force:
        output_fn(f"❌ 配置文件已存在：{config_path}")
        output_fn("💡 如需覆盖重建，请加上 --force；或先运行 `mochipaw check` 检查现有配置。")
        return 1

    env_info = detect_host_environment()
    backends = env_info["backends"]
    default_backend = next((b for b in ("agy", "codex", "dsh") if backends[b]["found"]), "agy")

    output_fn("=== MochiPaw 快速初始化向导 ===")
    output_fn(
        "检测到本机 Agent CLI："
        + "  ".join(
            f"{b}({'已安装' if backends[b]['found'] else '未检测到'})"
            for b in ("agy", "codex", "dsh")
        )
    )

    backend = default_backend
    app_id = ""
    client_secret = ""
    allowed_openids: list[str] = []
    enable_arknights = bool(env_info["maa_dir"])
    maa_dir = str(env_info["maa_dir"] or "")
    mumu_mgr = str(env_info["mumu_manager_path"] or "")
    mumu_main = str(env_info["mumu_main_path"] or "")
    adb_path = str(env_info["adb_path"] or "")

    if not non_interactive:
        try:
            raw_b = input_fn(f"\n[1/4] 默认 Agent 后端 (agy / codex / dsh) [默认 {default_backend}]: ").strip().lower()
            if raw_b in ("agy", "codex", "dsh"):
                backend = raw_b
            elif raw_b:
                output_fn(f"⚠️ 未识别后端 '{raw_b}'，继续使用默认 {default_backend}。")

            output_fn("\n[2/4] 官方 QQ 机器人凭证（可回车跳过，稍后填入 .env）：")
            app_id = input_fn("  QQ_BOT_APP_ID: ").strip()
            if app_id:
                client_secret = input_fn("  QQ_BOT_CLIENT_SECRET: ").strip()

            raw_oid = input_fn(
                "\n[3/4] 授权私聊 user_openid（留空保持 Fail-Closed，首次私聊会自动提示你的 openid）: "
            ).strip()
            if raw_oid:
                allowed_openids = [x.strip() for x in raw_oid.split(",") if x.strip()]

            ark_default = "Y/n" if enable_arknights else "y/N"
            raw_ark = input_fn(f"\n[4/4] 是否启用《明日方舟》MAA / 模拟器自动化插件？({ark_default}): ").strip().lower()
            if raw_ark in ("y", "yes", "1", "是"):
                enable_arknights = True
            elif raw_ark in ("n", "no", "0", "否"):
                enable_arknights = False

            if enable_arknights:
                maa_hint = f" [默认 {maa_dir}]" if maa_dir else " [例如 D:\\MAA]"
                raw_maa = input_fn(f"  MAA 安装目录{maa_hint}: ").strip()
                if raw_maa:
                    maa_dir = raw_maa
                if mumu_mgr:
                    output_fn(f"  已自动识别 MuMu 12：{mumu_mgr}")
                if adb_path:
                    output_fn(f"  已自动识别 ADB：{adb_path}")
        except (EOFError, KeyboardInterrupt):
            output_fn("\n已取消初始化，未写入任何文件。")
            return 130

    mcp_token = secrets.token_urlsafe(32)
    yaml_text = build_minimal_config_yaml(
        backend=backend,
        mcp_token=mcp_token,
        allowed_openids=allowed_openids,
        enable_arknights=enable_arknights,
        maa_dir=maa_dir,
        mumu_manager_path=mumu_mgr,
        mumu_main_path=mumu_main,
        adb_path=adb_path,
    )
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml_text, encoding="utf-8")

    env_path = config_path.parent / ".env"
    env_updates: dict[str, str] = {}
    if app_id:
        env_updates["QQ_BOT_APP_ID"] = app_id
    if client_secret:
        env_updates["QQ_BOT_CLIENT_SECRET"] = client_secret
    if env_updates:
        _upsert_env_file(env_path, env_updates)

    output_fn(f"\n✅ 已生成配置文件：{config_path}")
    if env_updates:
        output_fn(f"✅ 已写入 QQ 凭证至：{env_path}（切勿提交至 Git）")
    output_fn("✅ 已自动生成本地 MCP 随机 Bearer 鉴权令牌（已写入 config.yaml）。")
    output_fn("\n下一步：")
    step = 1
    if not app_id:
        output_fn(f"  {step}. 在 {env_path} 中填入 QQ_BOT_APP_ID 与 QQ_BOT_CLIENT_SECRET")
        step += 1
    output_fn(f"  {step}. 运行 `mochipaw check -c {config_path}` 验证环境")
    step += 1
    output_fn(f"  {step}. 运行 `mochipaw acp-qq -c {config_path}` 启动服务")
    if not allowed_openids:
        step += 1
        output_fn(f"  {step}. 在 QQ 给机器人发一条消息获取你的 openid，填入 allowed_openids 后重启即可使用")
    return 0
