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
from typing import Any, Callable

from mochipaw.bot.onebot_v11 import IncomingQQMessage, OneBotV11Server, download_qq_images
from mochipaw.bot.router import MessageRouter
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
from mochipaw.core.agent import GameAgent
from mochipaw.core.registry import ToolRegistry
from mochipaw.core.task_manager import TaskManager
from mochipaw.core.types import ImageAttachment, SessionContext
from mochipaw.games.arknights.plugin import ArknightsPlugin
from mochipaw.llm.openai_client import OpenAICompatClient
from mochipaw.mcp.server import MCPProtocolHandler, StreamableHTTPMCPServer, run_stdio_server

logger = logging.getLogger(__name__)


def build_application(
    config: AppConfig,
    *,
    config_path: Path | str = "config.yaml",
    on_restart_requested: Callable[[], None] | None = None,
) -> tuple[MessageRouter, ToolRegistry, TaskManager]:
    config.ensure_directories()
    registry = ToolRegistry()
    task_manager = TaskManager()

    ark_plugin: ArknightsPlugin | None = None
    if config.arknights.enabled:
        ark_plugin = ArknightsPlugin(config=config, task_manager=task_manager)
        registry.register_plugin(ark_plugin)

    llm_client = OpenAICompatClient(config.llm)
    agent = GameAgent(llm_config=config.llm, llm_client=llm_client, registry=registry)
    router = MessageRouter(
        config=config,
        agent=agent,
        registry=registry,
        task_manager=task_manager,
        arknights_plugin=ark_plugin,
        config_path=config_path,
        on_restart_requested=on_restart_requested,
    )
    return router, registry, task_manager


async def run_server(config: AppConfig, config_path: Path | str = "config.yaml") -> int:
    stop_event = asyncio.Event()
    restart_flag = {"requested": False}

    def _on_restart() -> None:
        restart_flag["requested"] = True
        stop_event.set()

    router, registry, task_manager = build_application(
        config,
        config_path=config_path,
        on_restart_requested=_on_restart,
    )
    await registry.startup_all()

    server_ref: list[OneBotV11Server] = []

    async def _on_qq_message(msg: IncomingQQMessage) -> None:
        server = server_ref[0]
        logger.info(
            "QQ [%s] from user=%s group=%s: %s",
            msg.message_type,
            msg.user_id,
            msg.group_id,
            msg.text[:120],
        )

        async def _notify(text: str, images: list[ImageAttachment]) -> None:
            try:
                await server.send_reply(msg, text, images=images)
            except Exception as exc:
                logger.warning("Failed to push notification to %s: %s", msg.session_id, exc)

        ctx = SessionContext(
            session_id=msg.session_id,
            user_id=msg.user_id,
            group_id=msg.group_id,
            notify_callback=_notify,
        )
        user_images = await download_qq_images(msg.image_urls) if msg.image_urls else []
        reply = await router.process(msg.text, ctx, user_images=user_images)
        await server.send_reply(msg, reply.text, images=reply.images)

    server = OneBotV11Server(config=config.onebot, on_message=_on_qq_message)
    server_ref.append(server)
    await server.start()

    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Shutting down MochiPaw server...")
    finally:
        await task_manager.shutdown()
        await server.stop()
        await registry.shutdown_all()

    if restart_flag["requested"]:
        return EXIT_CODE_RESTART
    return 0


async def run_cli(config: AppConfig) -> None:
    router, registry, task_manager = build_application(config)
    await registry.startup_all()

    async def _notify(text: str, images: list[ImageAttachment]) -> None:
        img_note = f" [附带 {len(images)} 张截图]" if images else ""
        print(f"\n[后台推送] {text}{img_note}\n你> ", end="", flush=True)

    ctx = SessionContext(session_id="cli:local", user_id=0, notify_callback=_notify)
    print("MochiPaw 本地交互调试端已启动（输入 /help 查看指令，输入 exit 退出）。")

    try:
        while True:
            try:
                user_text = await asyncio.to_thread(input, "你> ")
            except EOFError:
                break
            if user_text.strip().lower() in ("exit", "quit"):
                break
            if not user_text.strip():
                continue
            reply = await router.process(user_text, ctx)
            img_note = f" [附带 {len(reply.images)} 张截图]" if reply.images else ""
            print(f"AI> {reply.text}{img_note}")
    except KeyboardInterrupt:
        pass
    finally:
        await task_manager.shutdown()
        await registry.shutdown_all()


def run_check(config: AppConfig) -> int:
    print("=== MochiPaw 环境自检 ===")
    print(f"LLM Base URL : {config.llm.base_url}")
    print(f"LLM Model    : {config.llm.model}")
    print(f"LLM API Key  : {'已配置' if config.llm.api_key else '未配置（请在 config.yaml 或 .env 设置 LLM_API_KEY）'}")
    print(f"OneBot WS    : ws://{config.onebot.host}:{config.onebot.port}{config.onebot.ws_path}")
    print(f"Access Token : {'已配置' if config.onebot.access_token else '未配置（建议设置强随机 Token）'}")
    print(f"QQ 白名单    : users={config.onebot.allowed_users}, groups={config.onebot.allowed_groups}")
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
    skland_status = (
        "已配置 (cred,token)"
        if config.arknights.skland_cred
        else ("已配置 (通行证 token)" if config.arknights.skland_hg_token else "未配置（启用干员培养规划时在 config.yaml 或 .env 配置）")
    )
    print(f"森空岛凭证   : {skland_status} | 渠道={config.arknights.skland_channel}")
    print(f"Mock 模式    : {config.arknights.mock_mode}")

    checks = [
        ("MuMuManager.exe", Path(config.emulator.mumu_manager_path)),
        ("ADB 可执行文件", Path(config.emulator.adb_path)),
        ("MAA 目录", Path(config.arknights.maa_dir)),
        ("MaaCore.dll", Path(config.arknights.maa_dir) / "MaaCore.dll"),
        ("MAA gui.new.json", Path(config.arknights.maa_dir) / "config" / "gui.new.json"),
    ]
    for label, path in checks:
        exists = path.exists()
        status = "OK" if exists else "缺失（无模拟器环境测试可加 --mock）"
        print(f"  - {label:18s}: {status} ({path})")

    _, registry, _ = build_application(config)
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
    _, registry, task_manager = build_application(config)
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


def run_supervised_worker(
    command: str,
    *,
    config_path: Path,
    mock: bool = False,
    respawn_delay: float = 1.5,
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
    popen_kwargs: dict[str, Any] = {"env": env}
    if os.name == "nt" and windowless:
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        popen_kwargs["stdin"] = subprocess.DEVNULL
        popen_kwargs["stdout"] = subprocess.DEVNULL
        popen_kwargs["stderr"] = subprocess.DEVNULL

    while True:
        logger.info("[Supervisor] Launching worker: %s", " ".join(child_cmd))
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

        if rc == EXIT_CODE_RESTART:
            logger.info(
                "[Supervisor] Worker exited with restart code %d; respawning fresh process in %.1fs...",
                rc,
                respawn_delay,
            )
            time.sleep(respawn_delay)
            continue

        logger.info("[Supervisor] Worker exited with code %d; supervisor exiting.", rc)
        return rc


def _setup_logging(level_name: str, *, log_file: Path | None = None) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:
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
        description="MochiPaw — 通用游戏自动化 MCP Server、Agent CLI (AGY / DSH / Codex) × 官方 QQ Bot 桥接与 OneBot v11 助手",
    )
    parser.add_argument(
        "command",
        choices=["mcp", "acp-qq", "agy-qq", "install-agy-plugin", "serve", "cli", "check"],
        help="acp-qq (兼容别名 agy-qq): 启动常驻官方 QQ Bot + 本地 HTTP MCP + 通用 Agent 桥接 (AGY/DSH/Codex); install-agy-plugin: 安装 AGY 插件并写入 CLI MCP 权限; mcp: 启动通用 MCP Server; serve: 独立 OneBot v11; cli: 本地调试; check: 环境自检",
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
    parser.add_argument("--host", default="127.0.0.1", help="仅用于 mcp --transport http：监听地址")
    parser.add_argument("--port", type=int, default=8765, help="仅用于 mcp --transport http：监听端口")
    parser.add_argument("--path", default="/mcp", help="仅用于 mcp --transport http：MCP HTTP 路径")
    parser.add_argument("--token", default="", help="仅用于 mcp --transport http：Bearer 鉴权 Token（也可设 MCP_AUTH_TOKEN）")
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
        help="仅用于 acp-qq / agy-qq / serve：直接单进程运行，不启用内置自重启守护循环",
    )
    args = parser.parse_args(argv)

    config_path = Path(args.config)
    if not config_path.is_file():
        if args.mock and Path("config.example.yaml").is_file():
            config_path = Path("config.example.yaml")
        elif args.command in ("mcp", "install-agy-plugin") and Path("config.example.yaml").is_file():
            config_path = Path("config.example.yaml")

    config = load_config(config_path)
    if args.mock:
        config.arknights.mock_mode = True
    is_resident = args.command in ("acp-qq", "agy-qq", "serve")
    if is_resident:
        disable_windows_console_quick_edit()
        log_file = Path(config.runtime.data_dir) / "logs" / "mochipaw.log"
    else:
        log_file = None
    _setup_logging(config.runtime.log_level, log_file=log_file)

    if args.command == "check":
        return run_check(config)
    if args.command == "install-agy-plugin":
        if args.only_when_agy and config.acp_bridge.backend != "agy":
            print(f"[SKIP] 当前 acp_bridge.backend={config.acp_bridge.backend}，无需安装 AGY 插件。")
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
            return run_supervised_worker("acp-qq", config_path=config_path, mock=args.mock)
        return asyncio.run(run_acp_qq(config, config_path=config_path))
    if args.command == "mcp":
        asyncio.run(
            run_mcp(
                config,
                transport=args.transport,
                host=args.host,
                port=args.port,
                path=args.path,
                token=args.token,
            )
        )
        return 0
    if args.command == "cli":
        asyncio.run(run_cli(config))
        return 0
    if args.command == "serve":
        if not args.no_supervisor and not is_running_under_supervisor():
            return run_supervised_worker("serve", config_path=config_path, mock=args.mock)
        return asyncio.run(run_server(config, config_path=config_path))
    return 1


if __name__ == "__main__":
    sys.exit(main())
