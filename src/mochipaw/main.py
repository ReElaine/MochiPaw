from __future__ import annotations

import argparse
import asyncio
import logging
import logging.handlers
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from mochipaw.bridge.acp_runner import resolve_agy_binary, resolve_codex_base_command, resolve_dsh_command
from mochipaw.bridge.lifecycle import (
    ENV_SUPERVISED,
    EXIT_CODE_RESTART,
    is_running_under_supervisor,
    spawn_detached_relaunch,
)
from mochipaw.bridge.plugin_installer import install_agy_plugin
from mochipaw.bridge.service import AcpQQBridgeService
from mochipaw.config import AppConfig, load_config
from mochipaw.core.plugin_loader import load_configured_plugins
from mochipaw.core.registry import ToolRegistry
from mochipaw.core.task_manager import TaskManager
from mochipaw.mcp.server import MCPProtocolHandler, StreamableHTTPMCPServer, run_stdio_server
from mochipaw.game_hub import GameHubHTTPServer, GameHubService
from mochipaw.room import RoomHTTPServer, RoomHub, RoomStore

logger = logging.getLogger(__name__)


def build_registry(config: AppConfig) -> tuple[ToolRegistry, TaskManager]:
    config.ensure_directories()
    registry = ToolRegistry()
    task_manager = TaskManager()

    for plugin in load_configured_plugins(config, task_manager):
        registry.register_plugin(plugin)

    return registry, task_manager


def run_check(config: AppConfig) -> int:
    print("=== MochiPaw 环境自检 ===")
    print(f"QQ 官方 Bot  : app_id={'已配置' if config.qq_official.app_id else '未配置'}, sandbox={config.qq_official.sandbox}, allowed_openids={config.qq_official.allowed_openids}")
    backend = (config.acp_bridge.backend or "agy").strip().lower() or "agy"
    print(f"默认 ACP 后端: {backend}")
    agy_path = resolve_agy_binary(config.acp_bridge.agy_bin)
    agy_found = Path(agy_path).is_file() or (agy_path != config.acp_bridge.agy_bin)
    print(f"AGY CLI      : {agy_path} ({'OK' if agy_found else '未找到'})")
    dsh_cmd = resolve_dsh_command(config.acp_bridge.dsh_bin, profile=config.acp_bridge.dsh_profile)
    dsh_found = Path(dsh_cmd[0]).is_file() or (dsh_cmd[0] != config.acp_bridge.dsh_bin and dsh_cmd[0] != "cmd.exe")
    print(f"DSH CLI      : {' '.join(dsh_cmd)} ({'OK' if dsh_found else '未找到'})")
    codex_cmd = resolve_codex_base_command(config.acp_bridge.codex_bin)
    codex_head = codex_cmd[0] if codex_cmd else config.acp_bridge.codex_bin
    codex_target = codex_cmd[2] if (len(codex_cmd) >= 3 and Path(codex_head).name.lower() == "cmd.exe") else codex_head
    codex_found = Path(codex_target).is_file() or (codex_target != config.acp_bridge.codex_bin and codex_target != "cmd.exe")
    print(f"Codex CLI    : {' '.join(codex_cmd)} ({'OK' if codex_found else '未找到'})")

    registry, _ = build_registry(config)
    for plugin in registry.plugins:
        for line in plugin.check_environment():
            print(line)
    print(f"已加载插件   : {[p.name for p in registry.plugins]}")
    print(f"已注册工具   : {len(registry.list_tool_names())} 个 -> {', '.join(registry.list_tool_names())}")
    return 0


async def run_mcp(
    config: AppConfig,
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8765,
    path: str = "/mcp",
    token: str = "",
) -> None:
    registry, task_manager = build_registry(config)
    await registry.startup_all()
    handler = MCPProtocolHandler(registry=registry)

    try:
        if transport == "stdio":
            await run_stdio_server(handler)
        elif transport == "http":
            effective_token = token or os.environ.get("MCP_AUTH_TOKEN", "")
            server = StreamableHTTPMCPServer(
                handler=handler,
                host=host,
                port=port,
                path=path,
                auth_token=effective_token,
            )
            await server.start()
            stop_event = asyncio.Event()
            try:
                await stop_event.wait()
            except (KeyboardInterrupt, asyncio.CancelledError):
                pass
            finally:
                await server.stop()
        else:
            raise ValueError(f"Unsupported MCP transport: {transport}")
    finally:
        await task_manager.shutdown()
        await registry.shutdown_all()


async def run_game_hub(
    config: AppConfig,
    *,
    host: str | None = None,
    port: int | None = None,
    path: str | None = None,
    token: str = "",
) -> None:
    gcfg = config.game_hub
    listen_host = (host or gcfg.host or "127.0.0.1").strip() or "127.0.0.1"
    listen_port = int(port if port is not None else (gcfg.port or 8780))
    listen_path = (path or gcfg.path or "/mcp").strip() or "/mcp"
    effective_token = (token or gcfg.token or os.environ.get("MOCHIPAW_GAME_TOKEN", "")).strip()

    service = GameHubService(config=config, include_host_device=True)
    await service.startup()
    server = GameHubHTTPServer(
        service,
        host=listen_host,
        port=listen_port,
        path=listen_path,
        auth_token=effective_token,
    )
    await server.start()
    stop_event = asyncio.Event()
    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await server.stop()
        await service.shutdown()


async def run_room(
    config: AppConfig,
    *,
    host: str | None = None,
    port: int | None = None,
    token: str = "",
) -> None:
    rcfg = config.room
    listen_host = (host or rcfg.host or "127.0.0.1").strip() or "127.0.0.1"
    listen_port = int(port if port is not None else (rcfg.port or 8770))
    effective_token = (token or rcfg.token or os.environ.get("MOCHIPAW_ROOM_TOKEN", "")).strip()
    store = RoomStore(rcfg.data_dir or r"data\rooms")
    hub = RoomHub(
        store,
        context_max_bytes=rcfg.context_max_bytes,
        coalesce_window_ms=rcfg.coalesce_window_ms,
        member_reply_probability=rcfg.member_reply_probability,
        max_delegation_rounds=rcfg.max_delegation_rounds,
        max_delegation_hard_cap=rcfg.max_delegation_hard_cap,
        max_discussion_rounds=rcfg.max_discussion_rounds,
        max_discussion_hard_cap=rcfg.max_discussion_hard_cap,
        discussion_member_timeout_seconds=rcfg.discussion_member_timeout_seconds,
        max_peer_hops=rcfg.max_peer_hops,
        max_peer_hops_hard_cap=rcfg.max_peer_hops_hard_cap,
        max_peer_mentions_per_member=rcfg.max_peer_mentions_per_member,
        passive_reply_window_seconds=config.qq_official.group_passive_reply_window_seconds,
        allow_active_fallback=bool(rcfg.allow_active_fallback or config.qq_official.group_allow_active_fallback),
        election_enabled=rcfg.election_enabled,
        election_interval_hours=rcfg.election_interval_hours,
        election_allow_self_vote=rcfg.election_allow_self_vote,
    )
    server = RoomHTTPServer(hub, host=listen_host, port=listen_port, auth_token=effective_token)
    await server.start()
    stop_event = asyncio.Event()
    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await server.stop()


def disable_windows_console_quick_edit() -> bool:
    """Disable Windows Console QuickEdit Mode on this process's stdin to prevent output stalls."""
    if os.name != "nt":
        return False
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        std_input_handle = -10
        enable_quick_edit_mode = 0x0040
        enable_extended_flags = 0x0080

        handle = kernel32.GetStdHandle(std_input_handle)
        if not handle or handle == -1:
            return False
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        new_mode = (mode.value & ~enable_quick_edit_mode) | enable_extended_flags
        if new_mode == mode.value:
            return True
        return bool(kernel32.SetConsoleMode(handle, new_mode))
    except Exception:
        return False


def _is_windowless_runtime() -> bool:
    if os.environ.get("MOCHIPAW_BACKGROUND", "").strip() == "1":
        return True
    if sys.stderr is None:
        return True
    return Path(sys.executable).name.lower() == "pythonw.exe"


def _resolve_venv_python(*, prefer_windowless: bool = False) -> str:
    """Prefer the active virtualenv wrapper executable (important for uv trampolines on Windows)."""
    prefix = Path(sys.prefix)
    candidates: list[tuple[str, str]] = []
    if os.name == "nt" and prefer_windowless:
        candidates.append(("Scripts", "pythonw.exe"))
    candidates.extend([("Scripts", "python.exe"), ("bin", "python")])
    for rel in candidates:
        cand = prefix.joinpath(*rel)
        if cand.is_file():
            return str(cand)
    return sys.executable


async def run_acp_qq(config: AppConfig, config_path: Path | str = "config.yaml") -> int:
    service = AcpQQBridgeService(config=config, config_path=config_path)
    await service.start()
    try:
        await service.wait_until_stopped()
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Received stop signal; shutting down ACP-QQ bridge...")
    finally:
        await service.stop()

    if service.restart_requested:
        if is_running_under_supervisor():
            logger.info("Exiting worker with restart code %d for supervisor respawn.", EXIT_CODE_RESTART)
            return EXIT_CODE_RESTART
        relaunch_cmd = [
            _resolve_venv_python(prefer_windowless=_is_windowless_runtime()),
            "-m",
            "mochipaw",
            "acp-qq",
            "-c",
            str(config_path),
        ]
        if config.arknights.mock_mode:
            relaunch_cmd.append("--mock")
        logger.info("No outer supervisor detected; spawning detached relaunch helper.")
        spawn_detached_relaunch(relaunch_cmd, cwd=Path.cwd(), delay_seconds=2.0)
        return 0
    return 0


run_agy_qq = run_acp_qq


def _open_worker_stderr_log(path: Path, *, max_bytes: int = 2 * 1024 * 1024) -> Any:
    """Open worker stderr log in binary append mode with simple single-backup rotation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.is_file() and path.stat().st_size >= max_bytes:
            backup = path.with_name(f"{path.name}.1")
            os.replace(path, backup)
    except OSError:
        pass
    return path.open("ab")


def _read_stderr_tail(path: Path, start_offset: int, *, max_chars: int = 1200) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(max(0, start_offset))
            data = fh.read()
        text = data.decode("utf-8", errors="replace").strip()
        if len(text) > max_chars:
            return "..." + text[-max_chars:]
        return text
    except OSError:
        return ""


def run_supervised_worker(
    command: str,
    *,
    config_path: Path,
    mock: bool = False,
    respawn_delay: float = 1.5,
    stderr_log_path: Path | None = None,
) -> int:
    """Lightweight outer supervisor loop that respawns a fresh worker process on EXIT_CODE_RESTART (42)."""
    windowless = _is_windowless_runtime()
    child_cmd = [
        _resolve_venv_python(prefer_windowless=windowless),
        "-m",
        "mochipaw",
        command,
        "--no-supervisor",
        "-c",
        str(config_path),
    ]
    if mock:
        child_cmd.append("--mock")
    env = dict(os.environ)
    env[ENV_SUPERVISED] = "1"
    base_popen_kwargs: dict[str, Any] = {"env": env}
    if os.name == "nt" and windowless:
        base_popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        base_popen_kwargs["stdin"] = subprocess.DEVNULL
        base_popen_kwargs["stdout"] = subprocess.DEVNULL
        base_popen_kwargs["stderr"] = subprocess.DEVNULL

    while True:
        logger.info("[Supervisor] Launching worker: %s", " ".join(child_cmd))
        popen_kwargs = dict(base_popen_kwargs)
        stderr_file: Any = None
        stderr_offset = 0
        if os.name == "nt" and windowless and stderr_log_path is not None:
            try:
                stderr_file = _open_worker_stderr_log(stderr_log_path)
                stderr_offset = stderr_file.tell()
                popen_kwargs["stderr"] = stderr_file
            except OSError as exc:
                logger.warning("[Supervisor] Failed to open worker stderr log %s: %s", stderr_log_path, exc)
                stderr_file = None

        try:
            proc = subprocess.Popen(child_cmd, **popen_kwargs)
            rc = proc.wait()
        except KeyboardInterrupt:
            logger.info("[Supervisor] KeyboardInterrupt received; stopping worker...")
            try:
                proc.terminate()
                proc.wait(timeout=8.0)
            except Exception:
                pass
            return 0
        finally:
            if stderr_file is not None:
                try:
                    stderr_file.close()
                except OSError:
                    pass

        if rc == EXIT_CODE_RESTART:
            logger.info(
                "[Supervisor] Worker exited with restart code %d; respawning fresh process in %.1fs...",
                rc,
                respawn_delay,
            )
            time.sleep(respawn_delay)
            continue

        if rc != 0 and stderr_file is not None and stderr_log_path is not None:
            tail = _read_stderr_tail(stderr_log_path, stderr_offset)
            if tail:
                logger.error(
                    "[Supervisor] Worker exited with code %d; stderr captured in %s:\n%s",
                    rc,
                    stderr_log_path,
                    tail,
                )
            else:
                logger.error(
                    "[Supervisor] Worker exited with code %d (stderr log: %s); supervisor exiting.",
                    rc,
                    stderr_log_path,
                )
        else:
            logger.info("[Supervisor] Worker exited with code %d; supervisor exiting.", rc)
        return rc


def _setup_logging(
    level_name: str,
    *,
    log_file: Path | None = None,
    include_console: bool | None = None,
) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    handlers: list[logging.Handler] = []
    if include_console is None:
        # In windowless mode with a log file, keep sys.stderr reserved for raw startup tracebacks.
        include_console = (sys.stderr is not None) and not (log_file is not None and _is_windowless_runtime())
    if include_console and sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(
                log_file,
                maxBytes=5 * 1024 * 1024,
                backupCount=5,
                encoding="utf-8",
            )
        )
    if handlers:
        logging.basicConfig(
            level=level,
            handlers=handlers,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
            force=True,
        )
    else:
        logging.basicConfig(level=level, force=True)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(
        prog="mochipaw",
        description="MochiPaw — 通用游戏自动化 MCP Server & Agent CLI (AGY / DSH / Codex) × 官方 QQ Bot 桥接",
    )
    parser.add_argument(
        "command",
        choices=["mcp", "acp-qq", "agy-qq", "room", "game", "install-agy-plugin", "check"],
        help="acp-qq (兼容别名 agy-qq): 启动常驻官方 QQ Bot + 本地 HTTP MCP + 通用 Agent 桥接 (AGY/DSH/Codex); room: 启动宿主机共享群聊 Room HTTP Hub; game: 启动宿主机共享单实例游戏执行器 GameHub MCP 服务; install-agy-plugin: 安装 AGY 插件并写入 CLI MCP 权限; mcp: 启动通用 MCP Server; check: 环境自检",
    )
    parser.add_argument(
        "-c",
        "--config",
        default="config.yaml",
        help="YAML 配置文件路径（默认 config.yaml）",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="强制开启 Mock 模式（无需 MuMu/ADB/MaaCore.dll 即可调试）",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="仅用于 mcp 命令：stdio（默认，推荐本机 DSH/IDE）或 http（Streamable HTTP，适合跨机/容器接入）",
    )
    parser.add_argument("--host", default=None, help="用于 mcp --transport http（默认 127.0.0.1）或 room（默认读取 room.host）")
    parser.add_argument("--port", type=int, default=None, help="用于 mcp --transport http（默认 8765）或 room（默认读取 room.port / 8770）")
    parser.add_argument("--path", default="/mcp", help="仅用于 mcp --transport http：MCP HTTP 路径")
    parser.add_argument("--token", default="", help="用于 mcp --transport http（MCP_AUTH_TOKEN）或 room（MOCHIPAW_ROOM_TOKEN）Bearer 鉴权 Token")
    parser.add_argument(
        "--plugin-mode",
        choices=["http", "stdio"],
        default="http",
        help="仅用于 install-agy-plugin：http（默认，配合 agy-qq 常驻本地 MCP）或 stdio（独立使用 AGY 插件）",
    )
    parser.add_argument(
        "--skip-cli-permissions",
        action="store_true",
        help="仅用于 install-agy-plugin：跳过自动向 ~/.gemini/antigravity-cli/settings.json 写入 MCP 白名单",
    )
    parser.add_argument(
        "--only-when-agy",
        action="store_true",
        help="仅用于 install-agy-plugin：当 acp_bridge.backend 不是 agy（例如 dsh）时跳过安装并正常返回",
    )
    parser.add_argument(
        "--no-supervisor",
        action="store_true",
        help="仅用于 acp-qq / agy-qq：直接单进程运行，不启用内置自重启守护循环",
    )
    args = parser.parse_args(argv)

    config_path = Path(args.config)
    if not config_path.is_file():
        if args.mock and Path("config.example.yaml").is_file():
            config_path = Path("config.example.yaml")
        elif args.command in ("mcp", "install-agy-plugin", "room", "game") and Path("config.example.yaml").is_file():
            config_path = Path("config.example.yaml")

    if args.command in ("room", "game") and not config_path.is_file():
        config = AppConfig()
    else:
        config = load_config(config_path)
    if args.mock:
        config.arknights.mock_mode = True
    is_resident = args.command in ("acp-qq", "agy-qq")
    if is_resident:
        disable_windows_console_quick_edit()
        log_file = Path(config.runtime.data_dir) / "logs" / "mochipaw.log"
    elif args.command == "room":
        disable_windows_console_quick_edit()
        log_file = Path(config.runtime.data_dir) / "logs" / "mochipaw_room.log"
    elif args.command == "game":
        disable_windows_console_quick_edit()
        log_file = Path(config.runtime.data_dir) / "logs" / "mochipaw_game.log"
    else:
        log_file = None
    _setup_logging(config.runtime.log_level, log_file=log_file)

    if args.command == "check":
        return run_check(config)
    if args.command == "install-agy-plugin":
        if args.only_when_agy and config.acp_bridge.backend != "agy":
            print(f"[SKIP] 当前 acp_bridge.backend={config.acp_bridge.backend}，无需安装 AGY 插件。")
            return 0
        if args.only_when_agy and not config.acp_bridge.agy_plugin_sync:
            print("[SKIP] 已配置 acp_bridge.agy_plugin_sync=false，跳过全局 AGY 插件同步。")
            return 0
        info = install_agy_plugin(
            config=config,
            config_path=config_path,
            mode=args.plugin_mode,
            configure_cli_permissions=not args.skip_cli_permissions,
        )
        print(f"[OK] AGY 插件已安装至: {info['plugin_dir']} (mode={info['mcp_mode']})")
        if info.get("cli_settings_updated"):
            print(f"[OK] 已更新 AGY CLI 权限配置: {info['cli_settings_path']}")
            if info["added_permissions"]:
                print(f"     新增放行规则: {', '.join(info['added_permissions'])}")
        return 0
    if args.command in ("acp-qq", "agy-qq"):
        if not args.no_supervisor and not is_running_under_supervisor():
            stderr_log = Path(config.runtime.data_dir) / "logs" / "mochipaw_worker_stderr.log"
            return run_supervised_worker(
                "acp-qq",
                config_path=config_path,
                mock=args.mock,
                stderr_log_path=stderr_log,
            )
        return asyncio.run(run_acp_qq(config, config_path=config_path))
    if args.command == "room":
        asyncio.run(run_room(config, host=args.host, port=args.port, token=args.token))
        return 0
    if args.command == "game":
        asyncio.run(
            run_game_hub(
                config,
                host=args.host,
                port=args.port,
                path=args.path if args.path != "/mcp" else None,
                token=args.token,
            )
        )
        return 0
    if args.command == "mcp":
        asyncio.run(
            run_mcp(
                config,
                transport=args.transport,
                host=args.host or "127.0.0.1",
                port=args.port if args.port is not None else 8765,
                path=args.path,
                token=args.token,
            )
        )
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
