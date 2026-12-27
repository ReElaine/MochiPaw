from __future__ import annotations

import argparse
import asyncio
import errno
import json
import logging
import logging.handlers
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import yaml

from mochipaw import __version__
from mochipaw.bridge.acp_runner import resolve_agy_binary, resolve_codex_base_command, resolve_dsh_command
from mochipaw.bridge.lifecycle import (
    ENV_SUPERVISED,
    EXIT_CODE_RESTART,
    find_git_repo_root,
    get_git_head_info,
    is_running_under_supervisor,
    spawn_detached_relaunch,
)
from mochipaw.bridge.plugin_installer import install_agy_plugin
from mochipaw.bridge.service import AcpQQBridgeService
from mochipaw.cli_wizard import run_init_wizard
from mochipaw.config import AppConfig, load_config
from mochipaw.core.plugin_loader import load_configured_plugins
from mochipaw.core.registry import ToolRegistry
from mochipaw.core.task_manager import TaskManager
from mochipaw.game_hub import GameHubHTTPServer, GameHubService
from mochipaw.game_hub.client import derive_game_hub_base_url
from mochipaw.mcp.server import MCPProtocolHandler, StreamableHTTPMCPServer, run_stdio_server
from mochipaw.room import RoomHTTPServer, RoomHub, RoomStore

logger = logging.getLogger(__name__)


def build_registry(config: AppConfig) -> tuple[ToolRegistry, TaskManager]:
    config.ensure_directories()
    registry = ToolRegistry()
    task_manager = TaskManager()

    for plugin in load_configured_plugins(config, task_manager):
        registry.register_plugin(plugin)

    return registry, task_manager


def _probe_http_healthz(base_url: str, *, timeout: float = 1.5) -> tuple[bool, dict[str, Any] | str]:
    url = base_url.rstrip("/") + "/healthz"
    req = urllib.request.Request(url, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw.strip() else {}
            return resp.status == 200, (data if isinstance(data, dict) else {"raw": raw})
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def run_check(config: AppConfig, *, config_path: Path | None = None) -> int:
    ok_cnt = 0
    warn_cnt = 0
    err_cnt = 0
    is_mock = bool(config.arknights.mock_mode)

    def _ok(label: str, msg: str) -> None:
        nonlocal ok_cnt
        ok_cnt += 1
        print(f"[OK]   {label}: {msg}")

    def _warn(label: str, msg: str) -> None:
        nonlocal warn_cnt
        warn_cnt += 1
        print(f"[WARN] {label}: {msg}")

    def _err(label: str, msg: str) -> None:
        nonlocal err_cnt
        err_cnt += 1
        print(f"[ERR]  {label}: {msg}")

    def _info(label: str, msg: str) -> None:
        print(f"[INFO] {label}: {msg}")

    print(f"=== MochiPaw v{__version__} 环境诊断 ===")
    if config_path is not None:
        _ok("配置文件", f"{config_path} ({'Mock 模式' if is_mock else '生产模式'})")

    # 1. QQ Official credentials & Fail-Closed allowlists
    has_app = bool((config.qq_official.app_id or "").strip())
    has_secret = bool((config.qq_official.client_secret or "").strip())
    if has_app and has_secret:
        _ok("QQ 机器人凭证", f"已配置 (sandbox={config.qq_official.sandbox})")
    elif is_mock:
        _warn("QQ 机器人凭证", "未完整配置（Mock 调试模式下可忽略）")
    else:
        _err("QQ 机器人凭证", "缺少 qq_official.app_id 或 client_secret（请在 .env 或 config.yaml 中填写）")

    if config.qq_official.allowed_openids:
        _ok("QQ 私聊白名单", f"已授权 {len(config.qq_official.allowed_openids)} 个 openid")
    else:
        _warn("QQ 私聊白名单", "allowed_openids 为空（Fail-Closed 默认安全拦截；首次私聊会回复你的 openid）")

    if config.qq_official.group_enabled:
        if config.qq_official.allowed_group_openids:
            _ok("QQ 群聊白名单", f"已启用，授权 {len(config.qq_official.allowed_group_openids)} 个群")
        else:
            _warn("QQ 群聊白名单", "group_enabled=true 但 allowed_group_openids 为空（所有群消息将被拦截）")

    # 2. Agent CLI backends
    backend = (config.acp_bridge.backend or "agy").strip().lower() or "agy"
    agy_path = resolve_agy_binary(config.acp_bridge.agy_bin)
    agy_found = Path(agy_path).is_file() or (agy_path != config.acp_bridge.agy_bin)

    dsh_cmd = resolve_dsh_command(config.acp_bridge.dsh_bin, profile=config.acp_bridge.dsh_profile)
    dsh_found = Path(dsh_cmd[0]).is_file() or (dsh_cmd[0] != config.acp_bridge.dsh_bin and dsh_cmd[0] != "cmd.exe")

    codex_cmd = resolve_codex_base_command(config.acp_bridge.codex_bin)
    codex_head = codex_cmd[0] if codex_cmd else config.acp_bridge.codex_bin
    codex_target = codex_cmd[2] if (len(codex_cmd) >= 3 and Path(codex_head).name.lower() == "cmd.exe") else codex_head
    codex_found = Path(codex_target).is_file() or (codex_target != config.acp_bridge.codex_bin and codex_target != "cmd.exe")

    cli_map = {
        "agy": ("AGY CLI", agy_found, agy_path),
        "dsh": ("DSH CLI", dsh_found, " ".join(dsh_cmd)),
        "codex": ("Codex CLI", codex_found, " ".join(codex_cmd)),
    }
    def_label, def_found, def_desc = cli_map.get(backend, (backend.upper(), False, backend))
    if def_found:
        _ok(f"默认后端 ({backend})", f"{def_label} 已就绪 -> {def_desc}")
    elif is_mock:
        _warn(f"默认后端 ({backend})", f"未检测到 {def_label}（Mock 模式下可忽略）")
    else:
        _err(f"默认后端 ({backend})", f"未找到 {def_label}（当前解析路径：{def_desc}）")

    for b_id, (lbl, found, desc) in cli_map.items():
        if b_id != backend:
            _info(f"可选后端 ({b_id})", f"{'可用' if found else '未安装'} -> {desc}")

    # 3. Local HTTP MCP Bearer token
    if config.acp_bridge.mcp_enabled:
        if (config.acp_bridge.mcp_token or "").strip():
            _ok("本地 MCP 鉴权", f"已配置 Bearer Token (127.0.0.1:{config.acp_bridge.mcp_port})")
        else:
            _warn("本地 MCP 鉴权", "acp_bridge.mcp_token 为空（建议配置随机令牌以防本机进程误调）")

    # 4. Optional RoomHub / GameHub connectivity & token check
    if config.room.enabled:
        if not (config.room.token or "").strip():
            _warn("RoomHub 鉴权", "room.token 为空，建议设置强随机令牌")
        reachable, info = _probe_http_healthz(config.room.hub_url)
        if reachable and isinstance(info, dict):
            commit_s = f", commit={info.get('commit')}" if info.get("commit") else ""
            _ok("RoomHub 连通", f"{config.room.hub_url} 在线 (rooms={info.get('rooms', [])}{commit_s})")
        else:
            _warn("RoomHub 连通", f"{config.room.hub_url} 当前未运行或不可达（{info}）")

    if config.game_hub.enabled:
        if not (config.game_hub.token or "").strip():
            _warn("GameHub 鉴权", "game_hub.token 为空，建议设置强随机令牌")
        base_g = derive_game_hub_base_url(config.game_hub.url)
        reachable, info = _probe_http_healthz(base_g)
        if reachable and isinstance(info, dict):
            commit_s = f", commit={info.get('commit')}" if info.get("commit") else ""
            _ok("GameHub 连通", f"{base_g} 在线 (plugins={info.get('plugins', [])}{commit_s})")
        else:
            _warn("GameHub 连通", f"{base_g} 当前未运行或不可达（{info}）")

    # 5. Plugins & tools
    registry, _ = build_registry(config)
    for plugin in registry.plugins:
        for line in plugin.check_environment():
            lowered = line.lower()
            if not is_mock and ("缺失" in line or "未找到" in line or "不存在" in line):
                if "可选" in line or "森空岛" in line or "skland" in lowered:
                    _warn(f"插件 {plugin.name}", line)
                else:
                    _err(f"插件 {plugin.name}", line)
            else:
                _ok(f"插件 {plugin.name}", line)

    _info("已加载插件", ", ".join(p.name for p in registry.plugins) or "无（纯通用对话或使用远程 GameHub）")
    _info("已注册工具", f"{len(registry.list_tool_names())} 个 -> {', '.join(registry.list_tool_names()) or '无'}")
    print(f"=== 诊断汇总：{ok_cnt} 项通过，{warn_cnt} 项警告，{err_cnt} 项错误 ===")
    return 1 if err_cnt > 0 else 0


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
    config_path: Path | str = "config.yaml",
    host: str | None = None,
    port: int | None = None,
    path: str | None = None,
    token: str = "",
) -> int:
    gcfg = config.game_hub
    listen_host = (host or gcfg.host or "127.0.0.1").strip() or "127.0.0.1"
    listen_port = int(port if port is not None else (gcfg.port or 8780))
    listen_path = (path or gcfg.path or "/mcp").strip() or "/mcp"
    effective_token = (token or gcfg.token or os.environ.get("MOCHIPAW_GAME_TOKEN", "")).strip()
    startup_commit, _ = get_git_head_info(find_git_repo_root(Path.cwd()))

    service = GameHubService(config=config, include_host_device=True)
    await service.startup()
    stop_event = asyncio.Event()
    server = GameHubHTTPServer(
        service,
        host=listen_host,
        port=listen_port,
        path=listen_path,
        auth_token=effective_token,
        on_restart_requested=stop_event.set,
        startup_commit=startup_commit,
    )
    await server.start()
    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await server.stop()
        await service.shutdown()

    if server.restart_requested:
        if is_running_under_supervisor():
            logger.info("Exiting GameHub worker with restart code %d for supervisor respawn.", EXIT_CODE_RESTART)
            return EXIT_CODE_RESTART
        relaunch_cmd = [
            _resolve_venv_python(prefer_windowless=_is_windowless_runtime()),
            "-m",
            "mochipaw",
            "game",
            "-c",
            str(config_path),
        ]
        if host:
            relaunch_cmd.extend(["--host", host])
        if port is not None:
            relaunch_cmd.extend(["--port", str(port)])
        if path:
            relaunch_cmd.extend(["--path", path])
        if config.arknights.mock_mode:
            relaunch_cmd.append("--mock")
        logger.info("No outer supervisor detected for GameHub; spawning detached relaunch helper.")
        spawn_detached_relaunch(relaunch_cmd, cwd=Path.cwd(), delay_seconds=2.0)
        return 0
    return 0


async def run_room(
    config: AppConfig,
    *,
    config_path: Path | str = "config.yaml",
    host: str | None = None,
    port: int | None = None,
    token: str = "",
) -> int:
    rcfg = config.room
    listen_host = (host or rcfg.host or "127.0.0.1").strip() or "127.0.0.1"
    listen_port = int(port if port is not None else (rcfg.port or 8770))
    effective_token = (token or rcfg.token or os.environ.get("MOCHIPAW_ROOM_TOKEN", "")).strip()
    startup_commit, _ = get_git_head_info(find_git_repo_root(Path.cwd()))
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
    stop_event = asyncio.Event()
    server = RoomHTTPServer(
        hub,
        host=listen_host,
        port=listen_port,
        auth_token=effective_token,
        on_restart_requested=stop_event.set,
        startup_commit=startup_commit,
    )
    await server.start()
    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await server.stop()

    if server.restart_requested:
        if is_running_under_supervisor():
            logger.info("Exiting RoomHub worker with restart code %d for supervisor respawn.", EXIT_CODE_RESTART)
            return EXIT_CODE_RESTART
        relaunch_cmd = [
            _resolve_venv_python(prefer_windowless=_is_windowless_runtime()),
            "-m",
            "mochipaw",
            "room",
            "-c",
            str(config_path),
        ]
        if host:
            relaunch_cmd.extend(["--host", host])
        if port is not None:
            relaunch_cmd.extend(["--port", str(port)])
        logger.info("No outer supervisor detected for RoomHub; spawning detached relaunch helper.")
        spawn_detached_relaunch(relaunch_cmd, cwd=Path.cwd(), delay_seconds=2.0)
        return 0
    return 0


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
    extra_args: list[str] | None = None,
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
    if extra_args:
        child_cmd.extend(extra_args)
    env = dict(os.environ)
    env[ENV_SUPERVISED] = "1"
    base_popen_kwargs: dict[str, Any] = {"env": env}
    if os.name == "nt" and windowless:
        base_popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        base_popen_kwargs["stdin"] = subprocess.DEVNULL
        base_popen_kwargs["stdout"] = subprocess.DEVNULL
        base_popen_kwargs["stderr"] = subprocess.DEVNULL

    safe_cmd_parts: list[str] = []
    skip_next = False
    for part in child_cmd:
        if skip_next:
            safe_cmd_parts.append("***")
            skip_next = False
            continue
        safe_cmd_parts.append(part)
        if part == "--token":
            skip_next = True
    safe_cmd_str = " ".join(safe_cmd_parts)

    while True:
        logger.info("[Supervisor] Launching worker: %s", safe_cmd_str)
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


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-c",
        "--config",
        default=argparse.SUPPRESS,
        help="YAML 配置文件路径（默认 config.yaml）",
    )
    common.add_argument(
        "--debug",
        action="store_true",
        default=argparse.SUPPRESS,
        help="出错时输出完整 Python 异常堆栈以供排障",
    )

    mock_parent = argparse.ArgumentParser(add_help=False)
    mock_parent.add_argument(
        "--mock",
        action="store_true",
        default=argparse.SUPPRESS,
        help="强制开启 Mock 模式（无需 MuMu/ADB/MaaCore.dll 即可调试）",
    )

    parser = argparse.ArgumentParser(
        prog="mochipaw",
        description=f"MochiPaw v{__version__} — Agent CLI (AGY / DSH / Codex) × 官方 QQ Bot 桥接与本地游戏自动化执行器",
    )
    parser.add_argument("-c", "--config", default="config.yaml", help=argparse.SUPPRESS)
    parser.add_argument("--mock", action="store_true", default=False, help=argparse.SUPPRESS)
    parser.add_argument("--debug", action="store_true", default=False, help="出错时输出完整 Python 堆栈")
    parser.add_argument("-V", "--version", action="version", version=f"MochiPaw v{__version__}")

    sub = parser.add_subparsers(dest="command", metavar="<command>", required=True)

    p_init = sub.add_parser(
        "init",
        parents=[common],
        help="交互式快速初始化向导，生成精简安全的 config.yaml",
    )
    p_init.add_argument("--force", action="store_true", help="覆盖已存在的配置文件")
    p_init.add_argument("--non-interactive", action="store_true", help="按本机自动探测结果静默生成默认配置")

    sub.add_parser(
        "check",
        aliases=["doctor"],
        parents=[common, mock_parent],
        help="检查配置、QQ 凭证、Agent CLI、Hub 连通性与插件状态（别名：doctor）",
    )

    p_acp = sub.add_parser(
        "acp-qq",
        parents=[common, mock_parent],
        help="启动常驻官方 QQ Bot + 本地 HTTP MCP + Agent 桥接（AGY / DSH / Codex）",
    )
    p_acp.add_argument("--no-supervisor", action="store_true", help="单进程运行，禁用内置自重启守护循环")

    # Backward-compatible hidden alias (kept runnable without cluttering main help)
    p_agy = sub.add_parser("agy-qq", parents=[common, mock_parent])
    p_agy.add_argument("--no-supervisor", action="store_true", help="单进程运行，禁用内置自重启守护循环")

    p_room = sub.add_parser(
        "room",
        parents=[common],
        help="启动宿主机多 Bot 共享群聊协调中枢 RoomHub",
    )
    p_room.add_argument("--host", default=None, help="监听地址（默认读取 room.host / 127.0.0.1）")
    p_room.add_argument("--port", type=int, default=None, help="监听端口（默认读取 room.port / 8770）")
    p_room.add_argument("--token", default="", help="Bearer 鉴权令牌（默认读取 room.token 或 MOCHIPAW_ROOM_TOKEN）")
    p_room.add_argument("--no-supervisor", action="store_true", help="单进程运行，禁用内置自重启守护循环")

    p_game = sub.add_parser(
        "game",
        parents=[common, mock_parent],
        help="启动宿主机共享单实例游戏执行器 GameHub MCP 服务",
    )
    p_game.add_argument("--host", default=None, help="监听地址（默认读取 game_hub.host / 127.0.0.1）")
    p_game.add_argument("--port", type=int, default=None, help="监听端口（默认读取 game_hub.port / 8780）")
    p_game.add_argument("--path", default=None, help="MCP HTTP 路径（默认读取 game_hub.path / /mcp）")
    p_game.add_argument("--token", default="", help="Bearer 鉴权令牌（默认读取 game_hub.token 或 MOCHIPAW_GAME_TOKEN）")
    p_game.add_argument("--no-supervisor", action="store_true", help="单进程运行，禁用内置自重启守护循环")

    p_mcp = sub.add_parser(
        "mcp",
        parents=[common, mock_parent],
        help="独立启动 MochiPaw MCP Server（stdio 或 Streamable HTTP）",
    )
    p_mcp.add_argument("--transport", choices=["stdio", "http"], default="stdio", help="传输模式：stdio（默认）或 http")
    p_mcp.add_argument("--host", default="127.0.0.1", help="HTTP 监听地址（默认 127.0.0.1）")
    p_mcp.add_argument("--port", type=int, default=8765, help="HTTP 监听端口（默认 8765）")
    p_mcp.add_argument("--path", default="/mcp", help="HTTP MCP 路径（默认 /mcp）")
    p_mcp.add_argument("--token", default="", help="HTTP Bearer 令牌（默认读取 MCP_AUTH_TOKEN）")

    p_plug = sub.add_parser(
        "install-agy-plugin",
        parents=[common, mock_parent],
        help="安装全局 AGY 插件并写入 CLI MCP 权限白名单",
    )
    p_plug.add_argument("--plugin-mode", choices=["http", "stdio"], default="http", help="AGY MCP 接入模式（默认 http）")
    p_plug.add_argument("--skip-cli-permissions", action="store_true", help="跳过写入 ~/.gemini/antigravity-cli/settings.json")
    p_plug.add_argument("--only-when-agy", action="store_true", help="仅在当前配置使用 agy 后端且允许同步时执行")

    return parser


def _friendly_error(exc: Exception, *, config_path: Path, debug: bool) -> int:
    if debug:
        raise exc
    if isinstance(exc, FileNotFoundError):
        print(f"❌ 未找到配置文件：{config_path}", file=sys.stderr)
        print("💡 请先运行 `mochipaw init` 生成最小化配置，或使用 `-c <路径>` 指定已有配置文件。", file=sys.stderr)
        return 1
    if isinstance(exc, yaml.YAMLError):
        mark = getattr(exc, "problem_mark", None)
        loc = f"（第 {mark.line + 1} 行第 {mark.column + 1} 列）" if mark is not None else ""
        print(f"❌ 配置文件 YAML 语法错误{loc}：{config_path}", file=sys.stderr)
        print(f"   详情：{getattr(exc, 'problem', None) or exc}", file=sys.stderr)
        return 1
    if isinstance(exc, ValueError):
        print(f"❌ 配置校验失败：{exc}", file=sys.stderr)
        print("💡 可运行 `mochipaw check` 排查配置项，或加 `--debug` 查看详细堆栈。", file=sys.stderr)
        return 1
    if isinstance(exc, OSError):
        err_no = getattr(exc, "errno", None)
        win_err = getattr(exc, "winerror", None)
        if err_no == errno.EADDRINUSE or win_err == 10048:
            print(f"❌ 本地监听端口已被占用：{exc}", file=sys.stderr)
            print("💡 请检查是否已有同端口 MochiPaw 实例在运行，或调整配置中的监听端口。", file=sys.stderr)
            return 1
        print(f"❌ 系统 IO 错误：{exc}", file=sys.stderr)
        return 1
    print(f"❌ 启动失败 ({type(exc).__name__})：{exc}", file=sys.stderr)
    print("💡 如需定位完整堆栈，请加上 `--debug` 参数重试。", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = _build_parser()
    args = parser.parse_args(argv)
    cmd = str(args.command)
    debug = bool(getattr(args, "debug", False))
    mock_flag = bool(getattr(args, "mock", False))
    config_path = Path(str(getattr(args, "config", "config.yaml")))

    if cmd == "init":
        return run_init_wizard(
            config_path,
            force=bool(getattr(args, "force", False)),
            non_interactive=bool(getattr(args, "non_interactive", False)),
        )

    try:
        if not config_path.is_file():
            if mock_flag and Path("config.example.yaml").is_file():
                config_path = Path("config.example.yaml")
            elif cmd in ("mcp", "install-agy-plugin", "room", "game") and Path("config.example.yaml").is_file():
                config_path = Path("config.example.yaml")

        if cmd in ("room", "game") and not config_path.is_file():
            config = AppConfig()
        else:
            config = load_config(config_path)
        if mock_flag:
            config.arknights.mock_mode = True

        if cmd in ("acp-qq", "agy-qq"):
            disable_windows_console_quick_edit()
            log_file: Path | None = Path(config.runtime.data_dir) / "logs" / "mochipaw.log"
        elif cmd == "room":
            disable_windows_console_quick_edit()
            log_file = Path(config.runtime.data_dir) / "logs" / "mochipaw_room.log"
        elif cmd == "game":
            disable_windows_console_quick_edit()
            log_file = Path(config.runtime.data_dir) / "logs" / "mochipaw_game.log"
        else:
            log_file = None
        _setup_logging(config.runtime.log_level, log_file=log_file)

        if cmd in ("check", "doctor"):
            return run_check(config, config_path=config_path)

        if cmd == "install-agy-plugin":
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

        if cmd in ("acp-qq", "agy-qq"):
            if not args.no_supervisor and not is_running_under_supervisor():
                stderr_log = Path(config.runtime.data_dir) / "logs" / "mochipaw_worker_stderr.log"
                return run_supervised_worker(
                    "acp-qq",
                    config_path=config_path,
                    mock=mock_flag,
                    stderr_log_path=stderr_log,
                )
            return asyncio.run(run_acp_qq(config, config_path=config_path))

        if cmd == "room":
            if not args.no_supervisor and not is_running_under_supervisor():
                extra: list[str] = []
                if args.host:
                    extra.extend(["--host", args.host])
                if args.port is not None:
                    extra.extend(["--port", str(args.port)])
                if args.token:
                    extra.extend(["--token", args.token])
                stderr_log = Path(config.runtime.data_dir) / "logs" / "mochipaw_room_stderr.log"
                return run_supervised_worker(
                    "room",
                    config_path=config_path,
                    extra_args=extra,
                    stderr_log_path=stderr_log,
                )
            return asyncio.run(
                run_room(
                    config,
                    config_path=config_path,
                    host=args.host,
                    port=args.port,
                    token=args.token,
                )
            )

        if cmd == "game":
            if not args.no_supervisor and not is_running_under_supervisor():
                extra = []
                if args.host:
                    extra.extend(["--host", args.host])
                if args.port is not None:
                    extra.extend(["--port", str(args.port)])
                if args.path:
                    extra.extend(["--path", args.path])
                if args.token:
                    extra.extend(["--token", args.token])
                stderr_log = Path(config.runtime.data_dir) / "logs" / "mochipaw_game_stderr.log"
                return run_supervised_worker(
                    "game",
                    config_path=config_path,
                    mock=mock_flag,
                    extra_args=extra,
                    stderr_log_path=stderr_log,
                )
            return asyncio.run(
                run_game_hub(
                    config,
                    config_path=config_path,
                    host=args.host,
                    port=args.port,
                    path=args.path,
                    token=args.token,
                )
            )

        if cmd == "mcp":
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
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        return _friendly_error(exc, config_path=config_path, debug=debug)


if __name__ == "__main__":
    sys.exit(main())
