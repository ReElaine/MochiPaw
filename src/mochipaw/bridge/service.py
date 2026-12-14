from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from mochipaw import __version__
from mochipaw.bot.qq_official import (
    IMAGE_EXTENSIONS,
    InboundAttachment,
    OfficialQQMessage,
    OutboundFileError,
    QQOfficialBotClient,
    format_file_size,
    resolve_outbound_file,
    sanitize_inbound_filename,
)
from mochipaw.bridge.acp_runner import AcpRunner
from mochipaw.bridge.cli_updater import (
    CliCheckResult,
    CliUpdateResult,
    check_agy_update,
    check_codex_update,
    check_dsh_update,
    check_repo_update,
    format_cli_check_summary,
    format_cli_update_summary,
    update_agy_cli,
    update_codex_cli,
    update_dsh_cli,
)
from mochipaw.bridge.codex_app_server import format_codex_usage_summary
from mochipaw.bridge.lifecycle import (
    GitUpdateResult,
    RestartNotice,
    cleanup_stale_managed_pids,
    find_git_repo_root,
    get_git_head_info,
    pop_restart_notice,
    run_git_pull_ff_only,
    save_restart_notice,
    sync_dependencies_if_needed,
)
from mochipaw.bridge.plugin_installer import install_agy_plugin
from mochipaw.config import AppConfig
from mochipaw.core.registry import ToolRegistry, ToolSpec
from mochipaw.core.task_manager import TaskManager, TaskRecord, TaskStatus
from mochipaw.core.types import ImageAttachment, SessionContext, ToolResult
from mochipaw.games.arknights.plugin import ArknightsPlugin
from mochipaw.games.emulator.mumu import is_windows_process_running
from mochipaw.mcp.server import MCPProtocolHandler, StreamableHTTPMCPServer

logger = logging.getLogger(__name__)


def format_inbound_attachment_notes(msg: OfficialQQMessage) -> list[str]:
    """Format downloaded QQ attachments into clear prompt hints distinguishing images vs files."""
    notes: list[str] = []
    if msg.attachments:
        items = msg.attachments
    else:
        # Backwards compatibility for callers constructing OfficialQQMessage with attachment_paths only
        items = []
        for raw_path in msg.attachment_paths:
            p = Path(raw_path)
            ext = p.suffix.lower()
            kind = "image" if (not ext or ext in IMAGE_EXTENSIONS) else "file"
            size_bytes = p.stat().st_size if p.is_file() else 0
            items.append(
                InboundAttachment(
                    path=raw_path,
                    kind=kind,
                    filename=p.name or raw_path,
                    size_bytes=size_bytes,
                )
            )

    for att in items:
        if att.kind == "image":
            notes.append(f"[用户附带图片文件: {att.path}（文件名: {att.filename}），请用 read_file 查看图片内容]")
        else:
            ext = Path(att.filename).suffix.lower() or Path(att.path).suffix.lower()
            meta_parts: list[str] = [f"文件名: {att.filename}"]
            if ext:
                meta_parts.append(f"类型: {ext}")
            elif att.content_type:
                meta_parts.append(f"类型: {att.content_type}")
            if att.size_bytes > 0:
                meta_parts.append(f"大小: {format_file_size(att.size_bytes)}")
            meta_str = "，".join(meta_parts)
            action_hint = "如需查看内容请先检查压缩包内文件" if ext == ".zip" else "请用 read_file 读取文件内容"
            notes.append(f"[用户附带普通文件: {att.path}（{meta_str}），{action_hint}]")

    for skipped in msg.skipped_attachments:
        notes.append(f"[注：用户附带的另一个附件未能接收: {skipped}]")
    return notes


def _format_model_slug_hint(slug: str) -> str:
    s = (slug or "").strip()
    if s.startswith("[") and s.endswith("]"):
        try:
            arr = json.loads(s)
            if isinstance(arr, list) and arr:
                return "/".join(str(x) for x in arr)
        except Exception:
            pass
    return s


def _format_tokens_compact(count: int) -> str:
    n = max(0, int(count))
    if n >= 100_000:
        return f"{n / 1000:.0f}k"
    if n >= 1_000:
        return f"{n / 1000:.1f}k"
    return str(n)


def _format_auto_compact_notice(res: dict[str, Any]) -> str:
    before = res.get("before")
    after = res.get("after")
    dur = float(res.get("duration_seconds") or 0.0)
    dur_part = f"耗时 {dur:.1f}s" if dur > 0 else "完成"
    if (
        isinstance(before, tuple)
        and isinstance(after, tuple)
        and len(before) >= 1
        and len(after) >= 1
        and after[0] < before[0]
    ):
        return (
            f"🧹 已趁热缓存自动压缩上下文：{_format_tokens_compact(before[0])} → "
            f"{_format_tokens_compact(after[0])} tokens（{dur_part}）"
        )
    if isinstance(before, tuple) and len(before) >= 1 and before[0] > 0:
        return f"🧹 已趁热缓存自动压缩上下文（原 {_format_tokens_compact(before[0])} tokens，{dur_part}）"
    return f"🧹 已趁热缓存自动压缩上下文（{dur_part}）"


class AcpQQBridgeService:
    """Unified resident daemon hosting Official QQ Bot (WebSocket C2C), local Streamable HTTP MCP,
    on-demand agent sessions (Antigravity CLI `agy`, DeepSeek Harness `dsh`, or Codex App Server `codex`),
    and automatic reverse-wakeup on background task completion.
    """

    def __init__(
        self,
        config: AppConfig,
        agy_command_override: list[str] | None = None,
        config_path: Path | str = "config.yaml",
        repo_dir: Path | str | None = None,
        on_restart_requested: Callable[[], None] | None = None,
        git_pull_override: Callable[[Path], Awaitable[GitUpdateResult]] | None = None,
        plugin_sync_override: Callable[[], dict[str, Any]] | None = None,
        deps_sync_override: Callable[[Path], Awaitable[tuple[bool, str]]] | None = None,
        acp_command_override: list[str] | None = None,
        acp_command_overrides: dict[str, list[str]] | None = None,
        cli_check_override: Callable[[str], Awaitable[CliCheckResult]] | None = None,
        cli_update_override: Callable[[str], Awaitable[CliUpdateResult]] | None = None,
        agy_brain_roots: list[Path] | None = None,
    ) -> None:
        self.config = config
        self.config.ensure_directories()
        self._config_path = Path(config_path)
        self._repo_dir = Path(repo_dir).resolve() if repo_dir is not None else find_git_repo_root(config.acp_bridge.workdir or Path.cwd())
        self._on_restart_requested = on_restart_requested
        self._git_pull_override = git_pull_override
        self._plugin_sync_override = plugin_sync_override
        self._deps_sync_override = deps_sync_override
        self._cli_check_override = cli_check_override
        self._cli_update_override = cli_update_override

        self._shutdown_event = asyncio.Event()
        self.restart_requested: bool = False
        self._restart_lock = asyncio.Lock()
        self._cli_update_lock = asyncio.Lock()
        self._restart_in_progress: bool = False
        self._pending_restart_trigger: bool = False

        self.registry = ToolRegistry()
        self.task_manager = TaskManager()
        self.ark_plugin: ArknightsPlugin | None = None
        if config.arknights.enabled:
            self.ark_plugin = ArknightsPlugin(config=config, task_manager=self.task_manager)
            self.registry.register_plugin(self.ark_plugin)

        cmd_override = acp_command_override if acp_command_override is not None else agy_command_override
        self.acp = AcpRunner(
            config=config.acp_bridge,
            command_override=cmd_override,
            command_overrides_by_backend=acp_command_overrides,
            agy_brain_roots=agy_brain_roots,
        )
        self.qq = QQOfficialBotClient(config=config.qq_official, on_message=self._handle_qq_message)

        # Active turn routing state (maps MCP side effects back to the triggering QQ user)
        self._active_turn_openid: str | None = None
        self._active_turn_token: int = 0
        self._last_active_openid: str | None = (
            config.qq_official.allowed_openids[0] if config.qq_official.allowed_openids else None
        )
        self._turn_user_images: list[ImageAttachment] = []
        self._turn_explicit_image_sent: bool = False
        self._auto_callback_counts: dict[str, int] = {}
        self._turn_locks: dict[str, asyncio.Lock] = {}
        self._last_shown_models: dict[tuple[str, str], list[tuple[str, str]]] = {}
        self._auto_compact_enabled_override: dict[str, bool] = {}
        self._auto_compact_tasks: dict[str, asyncio.Task[None]] = {}
        self._auto_compact_last_at: dict[str, float] = {}
        self._auto_compact_last_summary: dict[str, str] = {}
        self._auto_compact_running: set[str] = set()

        # Register bridge-specific QQ screenshot push tool so ACP agent can push saved screenshots anytime
        self._register_qq_bridge_tools()

        # Wire MCP server & background task completion listener
        mcp_ctx = SessionContext(session_id="mcp:acp-qq", notify_callback=self._on_mcp_notify)
        self.mcp_handler = MCPProtocolHandler(
            registry=self.registry,
            session_context=mcp_ctx,
            on_user_images=self._on_mcp_user_images,
        )
        self.mcp_server = StreamableHTTPMCPServer(
            handler=self.mcp_handler,
            host=config.acp_bridge.mcp_host,
            port=config.acp_bridge.mcp_port,
            path=config.acp_bridge.mcp_path,
            auth_token=config.acp_bridge.mcp_token,
        )
        self.task_manager.add_completion_listener(self._on_background_task_finished)

    @property
    def agy(self) -> AcpRunner:
        """Backward-compatible alias for `self.acp`."""
        return self.acp

    def _register_qq_bridge_tools(self) -> None:
        self.registry.register(
            ToolSpec(
                name="qq_send_image",
                description="将本机已保存的截图或图片文件直接发送到当前用户的 QQ 私聊窗口（适合推送结算截图或当前游戏画面）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "image_path": {
                            "type": "string",
                            "description": "本机图片绝对路径（例如回调给你的结算截图路径 D:\\MochiPaw\\data\\screenshots\\...）。",
                        },
                        "caption": {
                            "type": "string",
                            "description": "可选，附带在图片上的简短说明文字。",
                        },
                    },
                    "required": ["image_path"],
                },
                handler=self._tool_qq_send_image,
            )
        )
        self.registry.register(
            ToolSpec(
                name="qq_send_file",
                description=(
                    "将本机生成的非图片文件（PDF / Markdown / HTML / TXT / CSV / JSON / ZIP 等）以 QQ 文件卡片形式"
                    "发送到当前用户的 QQ 私聊窗口（支持 >5MB 大文件自动分片上传）。出于安全考虑仅允许发送配置目录内的文件"
                    "（默认 data 目录，建议先把要发送的文件写入 data\\qq_outbox\\），并拒绝 .env、config.yaml、私钥等敏感文件。"
                    "发送图片请改用 qq_send_image。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "file_path": {
                            "type": "string",
                            "description": "本机文件绝对路径（例如 D:\\MochiPaw\\data\\qq_outbox\\report.pdf）。",
                        },
                        "filename": {
                            "type": "string",
                            "description": "可选，接收端显示的文件名（默认取原文件名；省略扩展名时自动沿用原扩展名）。",
                        },
                        "caption": {
                            "type": "string",
                            "description": "可选，文件发送后附带的一句说明文字。",
                        },
                    },
                    "required": ["file_path"],
                },
                handler=self._tool_qq_send_file,
            )
        )

    def _outbound_allowed_roots(self) -> list[Path]:
        qcfg = self.config.qq_official
        raw_roots = [str(r).strip() for r in (qcfg.outbound_allowed_roots or []) if str(r).strip()]
        if not raw_roots:
            raw_roots = [self.config.runtime.data_dir, qcfg.outbound_media_dir]
        roots: list[Path] = []
        for r in raw_roots:
            try:
                p = Path(r).expanduser().resolve()
            except OSError:
                continue
            if p not in roots:
                roots.append(p)
        return roots

    @staticmethod
    def _outbound_display_name(resolved: Path, override: str) -> str:
        if not override.strip():
            return resolved.name
        stem, ext = sanitize_inbound_filename(override, fallback_stem="")
        stem = stem or resolved.stem or "file"
        return f"{stem}{ext or resolved.suffix}"

    async def _tool_qq_send_file(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        file_path = str(args.get("file_path") or "").strip()
        filename = str(args.get("filename") or "").strip()
        caption = str(args.get("caption") or "").strip()
        openid = self._active_turn_openid or self._last_active_openid
        if not openid:
            return ToolResult(output={"error": "当前没有关联的 QQ 用户会话，无法发送文件。"}, is_error=True)
        try:
            resolved = resolve_outbound_file(
                file_path,
                self._outbound_allowed_roots(),
                max_bytes=int(self.config.qq_official.outbound_max_file_bytes or 0),
            )
        except OutboundFileError as exc:
            return ToolResult(output={"error": str(exc)}, is_error=True)

        display_name = self._outbound_display_name(resolved, filename)
        size = resolved.stat().st_size
        try:
            await self.qq.send_c2c_local_file(openid, resolved, filename=display_name, caption=caption)
        except Exception as exc:
            logger.warning("qq_send_file failed for %s: %s", resolved, exc)
            return ToolResult(
                output={"error": f"QQ 文件发送失败：{type(exc).__name__}: {exc}", "file_path": str(resolved)},
                is_error=True,
            )
        self._turn_explicit_image_sent = True
        return ToolResult(
            output={
                "sent": True,
                "openid": openid,
                "file_path": str(resolved),
                "filename": display_name,
                "size": format_file_size(size),
            }
        )

    async def _tool_qq_send_image(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        image_path = str(args.get("image_path") or "").strip()
        caption = str(args.get("caption") or "").strip()
        openid = self._active_turn_openid or self._last_active_openid
        if not openid:
            return ToolResult(output={"error": "当前没有关联的 QQ 用户会话，无法发送图片。"}, is_error=True)
        path = Path(image_path)
        if not path.is_file():
            return ToolResult(output={"error": f"图片文件不存在: {image_path}"}, is_error=True)
        await self.qq.send_c2c_image_file(openid, path, caption=caption)
        self._turn_explicit_image_sent = True
        return ToolResult(output={"sent": True, "openid": openid, "image_path": str(path.resolve())})

    def _lock_for(self, openid: str) -> asyncio.Lock:
        lock = self._turn_locks.get(openid)
        if lock is None:
            lock = asyncio.Lock()
            self._turn_locks[openid] = lock
        return lock

    async def _on_mcp_notify(self, text: str, images: list[ImageAttachment]) -> None:
        """Capture intermediate notifications from background tasks (e.g. daily sub-chain progress)."""
        # Major completion handling is performed cleanly by _on_background_task_finished;
        # forward intermediate progress milestones ("📌 日常进度...") directly to QQ if desired.
        if text.startswith("📌"):
            openid = self._last_active_openid
            if openid:
                try:
                    await self.qq.send_c2c_text(openid, text)
                except Exception as exc:
                    logger.warning("Failed to forward progress notify to QQ: %s", exc)

    async def _on_mcp_user_images(self, images: list[ImageAttachment]) -> None:
        if images:
            self._turn_user_images.extend(images)

    async def start(self) -> None:
        # 1. Clean up any orphaned ACP/MCP subprocesses from a previous run before touching plugin files or MCP port
        data_dir = Path(self.config.runtime.data_dir)
        cleaned = cleanup_stale_managed_pids(data_dir)
        if cleaned:
            logger.info("Cleaned stale managed child PIDs on startup: %s", cleaned)

        notice = pop_restart_notice(data_dir)
        if notice and notice.trigger == "update":
            try:
                if self._plugin_sync_override is not None:
                    self._plugin_sync_override()
                elif (self.acp.backend == "agy" or "agy" in self.acp._backends.values()) and not self.config.arknights.mock_mode:
                    install_agy_plugin(config=self.config, config_path=self._config_path, mode="http")
            except Exception as exc:
                logger.warning("Post-update plugin sync skipped: %s", exc)

        await self.registry.startup_all()
        await self.mcp_server.start()
        self.acp.set_mcp_endpoint(
            f"http://{self.config.acp_bridge.mcp_host}:{self.mcp_server.bound_port}{self.config.acp_bridge.mcp_path}",
            self.config.acp_bridge.mcp_token,
        )
        self.qq.start_background()
        prewarm_tasks: list[asyncio.Task[None]] = []
        if self.config.acp_bridge.prewarm_on_startup:
            targets: list[str] = []
            for oid in list(self.config.qq_official.allowed_openids) + self.acp.known_session_keys():
                if oid and oid not in targets:
                    targets.append(oid)
            for oid in targets[:3]:
                prewarm_tasks.append(
                    asyncio.create_task(
                        self.acp._safe_prewarm(oid),
                        name=f"{self.acp.effective_backend(oid)}:startup_prewarm:{oid[:8]}",
                    )
                )
        if notice is not None and notice.openid:
            asyncio.create_task(
                self._deliver_restart_notice(notice, prewarm_tasks),
                name="acp-qq:restart_notice",
            )
        logger.info(
            "AcpQQBridgeService started (backend=%s, MCP=http://%s:%d%s, reverse_wakeup=%s, prewarm=%s, idle_timeout=%ds).",
            self.acp.backend,
            self.config.acp_bridge.mcp_host,
            self.mcp_server.bound_port,
            self.config.acp_bridge.mcp_path,
            self.config.acp_bridge.reverse_wakeup_enabled,
            self.config.acp_bridge.prewarm_on_startup,
            self.config.acp_bridge.idle_timeout_seconds,
        )

    async def _deliver_restart_notice(
        self,
        notice: RestartNotice,
        prewarm_tasks: list[asyncio.Task[None]],
    ) -> None:
        try:
            if prewarm_tasks:
                await asyncio.wait(prewarm_tasks, timeout=6.0)
            else:
                await asyncio.sleep(0.1)
            short_commit, oneline = get_git_head_info(self._repo_dir)
            elapsed = max(0.0, time.time() - notice.requested_at) if notice.requested_at else 0.0
            trigger_lbl = "/update 热更新" if notice.trigger == "update" else "/restart 重启"
            lines = [
                f"✅ MochiPaw 服务已重启就绪（{trigger_lbl}，耗时 {elapsed:.1f}s）！",
                f"• 当前版本：v{__version__} | Git：{oneline or short_commit}",
            ]
            if notice.prev_commit and short_commit and short_commit != "unknown" and notice.prev_commit != short_commit:
                lines.append(f"• 提交变更：{notice.prev_commit} → {short_commit}")
            if notice.plugin_synced:
                lines.append("• AGY 插件与规则已同步生效")
            if notice.deps_note:
                lines.append(f"• 依赖提示：{notice.deps_note}")
            await self.qq.send_c2c_text(notice.openid, "\n".join(lines))
        except Exception as exc:
            logger.warning("Failed to deliver post-restart notice to %s: %s", notice.openid, exc)

    def request_restart(self) -> None:
        """Signal the service event loop to shut down cleanly with restart intent."""
        self.restart_requested = True
        self._shutdown_event.set()
        if self._on_restart_requested is not None:
            try:
                self._on_restart_requested()
            except Exception as exc:
                logger.warning("on_restart_requested callback error: %s", exc)

    async def wait_until_stopped(self) -> None:
        await self._shutdown_event.wait()

    async def _finalize_restart(self, delay: float = 0.15) -> None:
        await asyncio.sleep(delay)
        self.request_restart()

    def _is_admin_openid(self, openid: str) -> bool:
        allowed = [o.strip() for o in self.config.qq_official.allowed_openids if o and o.strip()]
        return bool(allowed) and openid in allowed

    def _admin_denied_message(self, openid: str, cmd_name: str) -> str:
        allowed = [o.strip() for o in self.config.qq_official.allowed_openids if o and o.strip()]
        if not allowed:
            return (
                f"⛔ 出于安全保护，{cmd_name} 仅限白名单管理员使用。\n"
                f"当前 config.yaml 中 qq_official.allowed_openids 为空，请先把你的 openid 加入白名单后再执行：\n{openid}"
            )
        return f"⛔ 权限不足：仅白名单管理员可执行 {cmd_name}。"

    def _check_restart_blockers(self) -> str | None:
        active = self.task_manager.active_task()
        if active is not None:
            return f"后台任务正在运行：[{active.task_id}] {active.name} ({active.status.value})"
        if not self.config.arknights.mock_mode and is_windows_process_running("MAA.exe"):
            return "桌面版 MAA.exe 正在运行中"
        return None

    async def _handle_restart_command(self, msg: OfficialQQMessage, arg: str) -> str:
        if not self._is_admin_openid(msg.user_openid):
            return self._admin_denied_message(msg.user_openid, "/restart")

        tokens = {t.lower() for t in arg.split() if t.strip()}
        force = bool(tokens & {"force", "-f", "--force", "强制"})

        async with self._restart_lock:
            if self._restart_in_progress:
                return "⏳ 服务正在重启中，请勿重复触发，就绪后会自动通知你。"

            if not force:
                blocker = self._check_restart_blockers()
                if blocker:
                    return (
                        f"⚠️ 当前有任务未完成（{blocker}），已取消本次重启以防中断。\n"
                        "如需强制重启请发送：/restart force"
                    )

            prev_commit, _ = get_git_head_info(self._repo_dir)
            save_restart_notice(
                self.config.runtime.data_dir,
                RestartNotice(
                    trigger="restart",
                    openid=msg.user_openid,
                    group_openid=msg.group_openid,
                    prev_commit=prev_commit,
                    force=force,
                    requested_at=time.time(),
                ),
            )
            self._restart_in_progress = True
            self.cancel_pending_auto_compact()
            self._pending_restart_trigger = True
            return "🔄 正在重启 MochiPaw 服务，重启就绪后会自动通知你，请稍候…"

    async def _handle_check_updates_command(self, openid: str, arg: str) -> str:
        q = (arg or "").strip().lower()
        if q in ("agy", "antigravity"):
            targets = ["agy"]
            include_repo = False
        elif q in ("dsh", "deepseek"):
            targets = ["dsh"]
            include_repo = False
        elif q in ("codex", "openai", "openai-codex"):
            targets = ["codex"]
            include_repo = False
        elif q in ("cli", "tools", "backends"):
            targets = ["agy", "dsh", "codex"]
            include_repo = False
        elif q in ("", "all", "全部"):
            targets = ["agy", "dsh", "codex"]
            include_repo = True
        else:
            return "⚠️ 不支持的检查目标，可选：/update check [agy|dsh|codex|cli] 或 /version"

        async def _check_one(target: str) -> CliCheckResult:
            if self._cli_check_override is not None:
                return await self._cli_check_override(target)
            if target == "agy":
                return await check_agy_update(
                    self.config.acp_bridge,
                    agy_bin_override=self.acp._command_overrides_by_backend.get("agy"),
                )
            if target == "codex":
                return await check_codex_update(
                    self.config.acp_bridge,
                    codex_cmd_override=self.acp._command_overrides_by_backend.get("codex"),
                )
            return await check_dsh_update(
                self.config.acp_bridge,
                dsh_cmd_override=self.acp._command_overrides_by_backend.get("dsh"),
            )

        repo_task = (
            check_repo_update(
                self._repo_dir or self.config.acp_bridge.workdir,
                proxy_url=self.config.acp_bridge.proxy_url,
            )
            if include_repo
            else None
        )
        cli_tasks = [_check_one(t) for t in targets]
        if repo_task is not None:
            gathered = await asyncio.gather(repo_task, *cli_tasks)
            repo_info = gathered[0]
            cli_results = list(gathered[1:])
        else:
            repo_info = None
            cli_results = list(await asyncio.gather(*cli_tasks))

        return format_cli_check_summary(cli_results, repo_info=repo_info, app_version=__version__)

    async def _handle_cli_update_command(
        self,
        msg: OfficialQQMessage,
        targets: list[str],
        *,
        force: bool = False,
    ) -> str:
        cmd_label = "/update " + ("cli" if len(targets) > 1 else targets[0])
        if not self._is_admin_openid(msg.user_openid):
            return self._admin_denied_message(msg.user_openid, cmd_label)

        async with self._cli_update_lock:
            if not force:
                busy_targets = [t for t in targets if self.acp.is_backend_busy(t)]
                if busy_targets:
                    lbl = " / ".join(t.upper() for t in busy_targets)
                    return (
                        f"⚠️ {lbl} 当前有正在进行的对话轮次，已暂停更新以免打断推理。\n"
                        f"请先发 /stop 或稍后重试（或发送：{cmd_label} force）。"
                    )

            results: list[CliUpdateResult] = []
            for target in targets:
                affected = await self.acp.shutdown_backend(target)
                if affected:
                    await asyncio.sleep(0.3)

                if self._cli_update_override is not None:
                    res = await self._cli_update_override(target)
                elif target == "agy":
                    res = await update_agy_cli(
                        self.config.acp_bridge,
                        agy_bin_override=self.acp._command_overrides_by_backend.get("agy"),
                    )
                elif target == "codex":
                    res = await update_codex_cli(
                        self.config.acp_bridge,
                        codex_cmd_override=self.acp._command_overrides_by_backend.get("codex"),
                    )
                else:
                    res = await update_dsh_cli(
                        self.config.acp_bridge,
                        dsh_cmd_override=self.acp._command_overrides_by_backend.get("dsh"),
                    )
                results.append(res)
                self.acp.invalidate_backend_cache(target)
                for k in [k for k in self._last_shown_models if k[1] == target]:
                    self._last_shown_models.pop(k, None)

                if res.ok and self.config.acp_bridge.prewarm_on_startup and int(self.config.acp_bridge.idle_timeout_seconds) < 0:
                    prewarm_keys = list(affected)
                    if self.acp.effective_backend(msg.user_openid) == target and msg.user_openid not in prewarm_keys:
                        prewarm_keys.append(msg.user_openid)
                    for sk in prewarm_keys:
                        if self.acp.effective_backend(sk) == target:
                            asyncio.create_task(
                                self.acp._safe_prewarm(sk),
                                name=f"{target}:post_update_prewarm:{sk[:8]}",
                            )

            return format_cli_update_summary(results)

    async def _handle_update_command(self, msg: OfficialQQMessage, arg: str) -> str:
        tokens = [t.strip() for t in arg.split() if t.strip()]
        force_tokens = {"force", "-f", "--force", "强制"}
        force = any(t.lower() in force_tokens for t in tokens)
        non_force = [t.lower() for t in tokens if t.lower() not in force_tokens]

        if non_force:
            head = non_force[0]
            sub = non_force[1] if len(non_force) > 1 else ""
            if head in ("check", "检查", "status"):
                return await self._handle_check_updates_command(msg.user_openid, sub)
            if head in ("agy", "antigravity"):
                return await self._handle_cli_update_command(msg, ["agy"], force=force)
            if head in ("dsh", "deepseek"):
                return await self._handle_cli_update_command(msg, ["dsh"], force=force)
            if head in ("codex", "openai", "openai-codex"):
                return await self._handle_cli_update_command(msg, ["codex"], force=force)
            if head in ("cli", "tools", "backends"):
                return await self._handle_cli_update_command(msg, ["agy", "dsh", "codex"], force=force)
            return (
                f"⚠️ 未知 /update 子命令 '{head}'。"
                "可用：/update [force] | /update check | /update agy | /update dsh | /update codex | /update cli"
            )

        if not self._is_admin_openid(msg.user_openid):
            return self._admin_denied_message(msg.user_openid, "/update")

        async with self._restart_lock:
            if self._restart_in_progress:
                return "⏳ 服务正在更新/重启中，请勿重复触发，就绪后会自动通知你。"

            if not force:
                blocker = self._check_restart_blockers()
                if blocker:
                    return (
                        f"⚠️ 当前有任务未完成（{blocker}），已暂停热更新以防中断。\n"
                        "如需强制更新并重启请发送：/update force"
                    )

            repo_root = self._repo_dir or find_git_repo_root(self.config.acp_bridge.workdir or Path.cwd())
            if repo_root is None:
                return "❌ 未定位到 Git 仓库根目录，无法执行 /update。"

            self._restart_in_progress = True
            try:
                if self._git_pull_override is not None:
                    res = await self._git_pull_override(repo_root)
                else:
                    res = await run_git_pull_ff_only(
                        repo_root,
                        proxy_url=self.config.acp_bridge.proxy_url,
                        timeout=60.0,
                    )
            except Exception as exc:
                self._restart_in_progress = False
                return f"❌ 执行 git pull 时出错：{type(exc).__name__}: {exc}"

            if not res.ok:
                self._restart_in_progress = False
                return f"❌ 拉取更新失败，已中止更新（未覆盖本地文件）：\n{res.error_output[:1200]}"

            if not res.updated:
                self._restart_in_progress = False
                shown = res.new_oneline or res.new_commit or "unknown"
                return f"✅ 当前已是最新版本 {shown}，无需重启。"

            plugin_synced = False
            plugin_note = ""
            if self._plugin_sync_override is not None or self.acp.backend == "agy" or "agy" in self.acp._backends.values():
                try:
                    if self._plugin_sync_override is not None:
                        self._plugin_sync_override()
                    else:
                        install_agy_plugin(config=self.config, config_path=self._config_path, mode="http")
                    plugin_synced = True
                    plugin_note = "✅ AGY 插件与规则已同步"
                except Exception as exc:
                    plugin_note = f"⚠️ 插件同步出现警告（重启启动时将自动重试）：{exc}"
            elif self.acp.backend == "codex":
                plugin_note = "ℹ️ Codex 后端通过 App Server -c 覆盖自动挂载本地 MCP，无需插件同步"
            else:
                plugin_note = "ℹ️ DSH 后端通过标准 ACP mcpServers 自动挂载本地 MCP，无需插件同步"

            deps_note = ""
            if res.deps_changed:
                try:
                    if self._deps_sync_override is not None:
                        _, deps_note = await self._deps_sync_override(repo_root)
                    else:
                        _, deps_note = await sync_dependencies_if_needed(
                            repo_root,
                            proxy_url=self.config.acp_bridge.proxy_url,
                        )
                except Exception as exc:
                    deps_note = f"依赖清单有变更，自动同步失败：{exc}"

            save_restart_notice(
                self.config.runtime.data_dir,
                RestartNotice(
                    trigger="update",
                    openid=msg.user_openid,
                    group_openid=msg.group_openid,
                    prev_commit=res.old_commit,
                    target_commit=res.new_commit,
                    commits_summary=res.commits_summary,
                    plugin_synced=plugin_synced,
                    deps_note=deps_note,
                    force=force,
                    requested_at=time.time(),
                ),
            )
            self.cancel_pending_auto_compact()
            self._pending_restart_trigger = True

            reply_lines = [f"⬆️ 已拉取最新代码（{res.old_commit} → {res.new_commit}）："]
            if res.commits_summary:
                reply_lines.append(res.commits_summary[:600])
            if plugin_note:
                reply_lines.append(plugin_note)
            if deps_note:
                reply_lines.append(f"📦 {deps_note}")
            reply_lines.append("🔄 正在重启服务以生效，就绪后会自动通知你，请稍候…")
            return "\n".join(reply_lines)

    async def stop(self) -> None:
        logger.info("Shutting down AcpQQBridgeService...")
        self._shutdown_event.set()
        self.cancel_pending_auto_compact()
        await self.qq.close()
        await self.acp.shutdown()
        await self.task_manager.shutdown()
        await self.mcp_server.stop()
        await self.registry.shutdown_all()

    def is_auto_compact_enabled(self, openid: str) -> bool:
        if openid in self._auto_compact_enabled_override:
            return self._auto_compact_enabled_override[openid]
        return bool(self.config.acp_bridge.auto_compact_enabled)

    def cancel_pending_auto_compact(self, openid: str | None = None) -> None:
        if openid is not None:
            task = self._auto_compact_tasks.pop(openid, None)
            if task is not None and not task.done():
                task.cancel()
            return
        for key in list(self._auto_compact_tasks.keys()):
            task = self._auto_compact_tasks.pop(key, None)
            if task is not None and not task.done():
                task.cancel()

    def _auto_compact_cooldown_key(self, openid: str) -> str:
        eff_backend = self.acp.effective_backend(openid)
        cid = self.acp.get_conversation_id(openid) or ""
        return f"{openid}::{eff_backend}::{cid}"

    def _should_auto_compact(self, openid: str) -> tuple[bool, tuple[int, int] | None]:
        if not self.is_auto_compact_enabled(openid):
            return False, None
        cid = self.acp.get_conversation_id(openid) or ""
        if not cid:
            return False, None
        usage = self.acp.get_context_usage(openid)
        if usage is None:
            return False, None

        used, window = usage
        tok_th = int(self.config.acp_bridge.auto_compact_threshold_tokens)
        ratio_th = float(self.config.acp_bridge.auto_compact_threshold_ratio)
        over_tok = tok_th > 0 and used >= tok_th
        over_ratio = window > 0 and ratio_th > 0 and (used / window) >= ratio_th
        if not (over_tok or over_ratio):
            return False, usage

        cooldown = max(0, int(self.config.acp_bridge.auto_compact_cooldown_seconds))
        ckey = self._auto_compact_cooldown_key(openid)
        last_at = self._auto_compact_last_at.get(ckey)
        if cooldown > 0 and last_at is not None and (time.monotonic() - last_at) < cooldown:
            return False, usage
        return True, usage

    def _schedule_auto_compact(self, openid: str, expected_token: int) -> None:
        if self._shutdown_event.is_set() or self._restart_in_progress:
            return
        if self.task_manager.active_task() is not None:
            return
        should, _ = self._should_auto_compact(openid)
        if not should:
            return

        self.cancel_pending_auto_compact(openid)
        expected_backend = self.acp.effective_backend(openid)
        expected_cid = self.acp.get_conversation_id(openid) or ""
        if not expected_cid:
            return

        task = asyncio.create_task(
            self._delayed_auto_compact(openid, expected_token, expected_backend, expected_cid),
            name=f"acp:autocompact:{openid[:8]}",
        )
        self._auto_compact_tasks[openid] = task

    async def _delayed_auto_compact(
        self,
        openid: str,
        expected_token: int,
        expected_backend: str,
        expected_cid: str,
    ) -> None:
        me = asyncio.current_task()
        try:
            delay = max(0.0, float(self.config.acp_bridge.auto_compact_idle_delay_seconds))
            if delay > 0:
                await asyncio.sleep(delay)

            if self._shutdown_event.is_set() or self._restart_in_progress:
                return
            if not self.is_auto_compact_enabled(openid):
                return
            if self._active_turn_token != expected_token:
                return
            if self.acp.effective_backend(openid) != expected_backend:
                return
            if (self.acp.get_conversation_id(openid) or "") != expected_cid:
                return
            if self.acp.is_busy(openid) or self.task_manager.active_task() is not None:
                return
            should, _ = self._should_auto_compact(openid)
            if not should:
                return

            lock = self._lock_for(openid)
            async with lock:
                if self._shutdown_event.is_set() or self._restart_in_progress:
                    return
                if not self.is_auto_compact_enabled(openid):
                    return
                if self._active_turn_token != expected_token:
                    return
                if self.acp.effective_backend(openid) != expected_backend:
                    return
                if (self.acp.get_conversation_id(openid) or "") != expected_cid:
                    return
                if self.acp.is_busy(openid) or self.task_manager.active_task() is not None:
                    return

                ckey = self._auto_compact_cooldown_key(openid)
                self._auto_compact_last_at[ckey] = time.monotonic()
                self._auto_compact_running.add(openid)
                try:
                    res = await self.acp.compact_session(openid)
                finally:
                    self._auto_compact_running.discard(openid)

            if not res.get("ok"):
                if not res.get("skipped"):
                    logger.warning("Warm-cache auto-compact failed for %s: %s", openid, res.get("error"))
                return

            notice = _format_auto_compact_notice(res)
            self._auto_compact_last_summary[openid] = notice
            logger.info("Warm-cache auto-compact succeeded for %s: %s", openid, notice)
            if self.config.acp_bridge.auto_compact_notify:
                try:
                    await self.qq.send_c2c_text(openid, notice)
                except Exception as exc:
                    logger.warning("Failed to send auto-compact notice to %s: %s", openid, exc)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("Warm-cache auto-compact task error for %s: %s", openid, exc)
        finally:
            if me is not None and self._auto_compact_tasks.get(openid) is me:
                self._auto_compact_tasks.pop(openid, None)

    async def _handle_autocompact_command(self, openid: str, arg: str) -> str:
        val = (arg or "").strip().lower()
        if not val:
            on_off = "开启" if self.is_auto_compact_enabled(openid) else "关闭"
            tok_th = int(self.config.acp_bridge.auto_compact_threshold_tokens)
            ratio_th = float(self.config.acp_bridge.auto_compact_threshold_ratio)
            delay_s = int(self.config.acp_bridge.auto_compact_idle_delay_seconds)
            cd_s = int(self.config.acp_bridge.auto_compact_cooldown_seconds)
            th_parts: list[str] = []
            if tok_th > 0:
                th_parts.append(f"≥{_format_tokens_compact(tok_th)} tokens")
            if ratio_th > 0:
                th_parts.append(f"≥{ratio_th * 100:.0f}% 窗口")
            th_desc = " 或 ".join(th_parts) if th_parts else "已关闭阈值"
            lines = [
                f"🧹 趁热缓存自动压缩：当前{on_off}",
                f"• 触发条件：{th_desc}，回复后空闲 {delay_s}s 执行（冷却 {cd_s}s）",
            ]
            ctx_usage = self.acp.get_context_usage(openid)
            if ctx_usage and ctx_usage[1] > 0:
                used, size = ctx_usage
                pct = used / size * 100.0
                lines.append(f"• 当前上下文：{used:,} / {size:,} tokens（{pct:.1f}%）")
            pending = self._auto_compact_tasks.get(openid)
            if pending is not None and not pending.done():
                lines.append("• 待命状态：已排期，等待空闲窗口自动压缩（发任意新消息会自动取消）")
            last_sum = self._auto_compact_last_summary.get(openid)
            if last_sum:
                lines.append(f"• 最近记录：{last_sum}")
            lines.append("用法：/autocompact on | off | now")
            return "\n".join(lines)

        if val in ("on", "1", "true", "开", "开启", "enable"):
            self._auto_compact_enabled_override[openid] = True
            return "✅ 已开启趁热缓存自动压缩（将在高上下文且对话短暂空闲时自动整理并附带一行提示）。"
        if val in ("off", "0", "false", "关", "关闭", "disable"):
            self._auto_compact_enabled_override[openid] = False
            self.cancel_pending_auto_compact(openid)
            return "✅ 已关闭趁热缓存自动压缩（仍可随时手动发送 /compact）。"
        if val in ("now", "run", "立即", "立刻", "执行"):
            self.cancel_pending_auto_compact(openid)
            if self.acp.is_busy(openid) or openid in self._auto_compact_running:
                return "⚠️ 当前有正在进行的推理或压缩轮次，请稍后再试或先发 /stop。"
            lock = self._lock_for(openid)
            async with lock:
                if self.acp.is_busy(openid) or openid in self._auto_compact_running:
                    return "⚠️ 当前有正在进行的推理或压缩轮次，请稍后再试或先发 /stop。"
                self._auto_compact_running.add(openid)
                try:
                    res = await self.acp.compact_session(openid)
                finally:
                    self._auto_compact_running.discard(openid)
            if res.get("skipped") == "no_session":
                return "ℹ️ 当前还没有建立对话上下文，无需压缩。"
            if res.get("skipped"):
                return f"ℹ️ 当前无法压缩（{res.get('skipped')}）。"
            if not res.get("ok"):
                return f"⚠️ 上下文压缩失败：{res.get('error') or '未知错误'}"
            ckey = self._auto_compact_cooldown_key(openid)
            self._auto_compact_last_at[ckey] = time.monotonic()
            notice = _format_auto_compact_notice(res)
            self._auto_compact_last_summary[openid] = notice
            return notice
        return "⚠️ 参数无效，请使用：/autocompact [on|off|now]"

    async def _handle_backend_command(self, openid: str, arg: str) -> str:
        arg_clean = arg.strip()
        if not arg_clean:
            cur_lbl = self.acp.backend_display_name_for(openid)
            ov = self.acp.get_backend_override(openid)
            src_note = "会话热切换" if ov else "config.yaml 默认"
            warm = "热进程在线" if self.acp.is_process_warm(openid) else "待命"
            cur_model_raw = self.acp.effective_model(openid)
            cur_model = _format_model_slug_hint(cur_model_raw) if cur_model_raw else f"{cur_lbl} 默认"
            persona_lbl = self.acp.active_persona_label(openid)
            agy_ok, _ = self.acp.check_backend_available("agy")
            dsh_ok, _ = self.acp.check_backend_available("dsh")
            codex_ok, _ = self.acp.check_backend_available("codex")
            lines = [
                f"🔌 当前 Agent 后端：{cur_lbl}（{src_note} | {warm}）",
                f"🤖 当前模型：{cur_model}" + (f" | 🎭 人设：{persona_lbl}" if persona_lbl else ""),
                f"• agy — Antigravity CLI（{'✅ 可用' if agy_ok else '❌ 未检测到'}）",
                f"• dsh — DeepSeek Harness（{'✅ 可用' if dsh_ok else '❌ 未检测到'}）",
                f"• codex — Codex App Server（{'✅ 可用' if codex_ok else '❌ 未检测到'}）",
                "",
                "用法：/backend agy  |  /backend dsh  |  /backend codex  |  /backend default",
            ]
            return "\n".join(lines)

        if self.acp.is_busy(openid):
            return "⚠️ 当前有正在进行的推理轮次，请等待回复完成或先发 /stop 后再切换后端。"

        try:
            self.cancel_pending_auto_compact(openid)
            info = await self.acp.set_backend(openid, arg_clean)
        except ValueError:
            return f"⚠️ 不支持的后端 '{arg_clean}'，可选：agy | dsh | codex | default。"
        except (FileNotFoundError, RuntimeError, Exception) as exc:
            return f"⚠️ 切换后端失败：{exc}"

        new_b = info["new_backend"]
        old_b = info["old_backend"]
        lbl_map = {"agy": "AGY", "dsh": "DSH", "codex": "Codex"}
        new_lbl = lbl_map.get(new_b, new_b.upper())
        old_lbl = lbl_map.get(old_b, old_b.upper())
        status_note = "热进程已预热就绪" if info["warm"] else "已就绪（下一条消息按需拉起）"
        model_txt = _format_model_slug_hint(info["model"]) if info["model"] else f"{new_lbl} 默认"
        persona_txt = info["persona"]
        if not info["changed"]:
            return f"ℹ️ 当前已在使用 {new_lbl} 后端（{status_note}，模型：{model_txt}）。"

        lines = [
            f"✅ 已将后端从 {old_lbl} 热切换为：{new_lbl}（{status_note}，QQ 与 MCP 服务保持不重启）",
            f"🤖 当前模型：{model_txt}" + (f" | 🎭 人设：{persona_txt}" if persona_txt else ""),
            f"💡 {old_lbl} 与 {new_lbl} 的对话上下文与模型设置相互独立保留，随时可再切回。",
        ]
        return "\n".join(lines)

    async def _handle_model_command(self, openid: str, arg: str) -> str:
        eff_backend = self.acp.effective_backend(openid)
        backend_lbl = self.acp.backend_display_name_for(openid)
        arg_clean = arg.strip()
        if arg_clean.lower() in ("default", "reset", "auto", "默认"):
            persona_changed = await self.acp.set_model(openid, "")
            default_slug, default_disp = await self.acp.get_default_model(session_key=openid)
            shown = (
                f"{default_disp} [{_format_model_slug_hint(default_slug)}]"
                if default_slug and default_disp != default_slug
                else (default_slug or f"{backend_lbl} 默认模型")
            )
            persona_lbl = self.acp.active_persona_label(openid)
            if persona_changed and persona_lbl:
                return f"✅ 已恢复为默认模型：{shown}\n🎭 已同步切换人设：{persona_lbl}（独立对话上下文，不串戏）。"
            return f"✅ 已恢复为默认模型：{shown}（保留当前对话上下文，下一条消息生效）。"

        cache_key = (openid, eff_backend)
        if arg_clean.isdigit() and cache_key in self._last_shown_models:
            models = list(self._last_shown_models[cache_key])
        else:
            try:
                models = await self.acp.list_models(session_key=openid, force_refresh=(not arg_clean))
            except Exception as exc:
                return f"⚠️ 获取 {backend_lbl} 可用模型列表失败：{exc}"

        current_override = self.acp.effective_model(openid)
        if not arg_clean:
            self._last_shown_models[cache_key] = list(models)
            active_slug = current_override
            active_label = ""
            if not active_slug:
                try:
                    def_slug, def_disp = await self.acp.get_default_model(session_key=openid)
                    active_slug = def_slug
                    active_label = (
                        f"{def_disp} [{_format_model_slug_hint(def_slug)}]（{backend_lbl} 默认）"
                        if def_slug
                        else f"{backend_lbl} 默认"
                    )
                except Exception:
                    active_label = f"{backend_lbl} 默认"
            else:
                matched_slug = self.acp._match_model_value(active_slug, models)
                active_slug = matched_slug
                disp = next((d for s, d in models if s == matched_slug), matched_slug)
                active_label = f"{disp} [{_format_model_slug_hint(matched_slug)}]"

            cur_effort = self.acp.effective_effort(openid) or "默认"
            persona_lbl = self.acp.active_persona_label(openid)
            eff_choices = "|".join(eid for eid, _ in self.acp.available_efforts(openid))
            lines = [
                f"🤖 当前模型（{backend_lbl}）：{active_label}",
                f"🧠 推理深度：{cur_effort}" + (f" | 🎭 当前人设：{persona_lbl}" if persona_lbl else ""),
                "",
                "可用模型（发 /model 序号 或 /model 关键词 即可切换）：",
            ]
            for i, (slug, display) in enumerate(models, start=1):
                mark = " ✅" if active_slug and slug == active_slug else ""
                lines.append(f"{i}. {display}  [{_format_model_slug_hint(slug)}]{mark}")
            lines.append("")
            lines.append("用法：/model 2  |  /model 关键词  |  /model default")
            lines.append(f"推理深度：/effort {eff_choices}|default")
            return "\n".join(lines)

        chosen: tuple[str, str] | None = None
        if arg_clean.isdigit():
            idx = int(arg_clean)
            if 1 <= idx <= len(models):
                chosen = models[idx - 1]
            else:
                return f"⚠️ 模型序号超出范围（1~{len(models)}），请先发 /model 查看列表。"
        else:
            q = arg_clean.lower()
            exact = [
                m
                for m in models
                if m[0].lower() == q or _format_model_slug_hint(m[0]).lower() == q or m[1].lower() == q
            ]
            if len(exact) == 1:
                chosen = exact[0]
            else:
                partial = [
                    m
                    for m in models
                    if q in m[0].lower() or q in _format_model_slug_hint(m[0]).lower() or q in m[1].lower()
                ]
                if len(partial) == 1:
                    chosen = partial[0]
                elif len(partial) > 1:
                    lines = [f"🔍 匹配到多个包含 '{arg_clean}' 的模型，请用完整名称或 /model 序号 指定："]
                    for m in partial[:10]:
                        idx_in_all = models.index(m) + 1
                        lines.append(f"{idx_in_all}. {m[1]}  [{_format_model_slug_hint(m[0])}]")
                    return "\n".join(lines)
                else:
                    return f"⚠️ 未找到模型 '{arg_clean}'，请发 /model 查看当前可用模型列表。"

        assert chosen is not None
        slug, display = chosen
        self.cancel_pending_auto_compact(openid)
        persona_changed = await self.acp.set_model(openid, slug)
        persona_lbl = self.acp.active_persona_label(openid)
        hint = _format_model_slug_hint(slug)
        if persona_changed and persona_lbl:
            return (
                f"✅ 已切换模型为：{display} [{hint}]\n"
                f"🎭 已同步切换人设：{persona_lbl}（独立对话上下文，切回原模型也会保留各自记忆）"
            )
        return f"✅ 已切换模型为：{display} [{hint}]\n（已保留当前对话上下文，下一条消息立即生效）"

    async def _handle_effort_command(self, openid: str, arg: str) -> str:
        efforts = self.acp.available_efforts(openid)
        allowed = [eid for eid, _ in efforts if eid]
        allowed_str = " | ".join(allowed)
        val = arg.strip().lower()
        if not val:
            cur = self.acp.effective_effort(openid) or "默认"
            return f"🧠 当前推理深度：{cur}\n可设置：/effort {allowed_str} | default"
        if val in ("default", "reset", "auto", "默认"):
            await self.acp.set_effort(openid, "")
            return "✅ 已恢复默认推理深度（下一条消息生效）。"
        matched = next((eid for eid in allowed if eid.lower() == val), None)
        if matched is None:
            return f"⚠️ 无效的推理深度 '{val}'，当前后端可选值：{', '.join(allowed)} 或 default。"
        await self.acp.set_effort(openid, matched)
        return f"✅ 已将推理深度设为：{matched}（保留当前对话上下文，下一条消息生效）。"

    async def _handle_usage_command(self, openid: str, cli_cmd: str = "/usage") -> str:
        eff_backend = self.acp.effective_backend(openid)
        if eff_backend == "codex":
            try:
                usage_info = await self.acp.get_codex_account_usage(openid)
            except Exception as exc:
                return f"⚠️ 查询 Codex 配额失败：{exc}"
            return format_codex_usage_summary(
                usage_info,
                context_usage=self.acp.get_context_usage(openid),
            )

        if not self.acp.supports_usage_cli_for(openid):
            backend_lbl = self.acp.backend_display_name_for(openid)
            ctx_usage = self.acp.get_context_usage(openid)
            if ctx_usage:
                used, size = ctx_usage
                pct = (used / size * 100.0) if size > 0 else 0.0
                return (
                    f"ℹ️ 当前使用 {backend_lbl} 后端，无 AGY 账号配额统计。\n"
                    f"📊 当前会话上下文占用：{used:,} / {size:,} tokens（{pct:.1f}%）"
                )
            return f"ℹ️ 当前使用 {backend_lbl} 后端，不支持 AGY 账号配额查询。"
        try:
            rc, out, err = await self.acp.run_cli_oneshot(["-p", cli_cmd], timeout=25.0)
        except Exception as exc:
            return f"⚠️ 查询 {cli_cmd} 失败：{exc}"
        if rc != 0 and not out:
            return f"⚠️ {cli_cmd} 返回错误：{err or f'exit={rc}'}"
        if cli_cmd == "/usage" and out:
            lines = ["📊 AGY 当前模型配额："]
            for raw in out.splitlines():
                parts = [p.strip() for p in raw.split("\t") if p.strip()]
                if len(parts) >= 3:
                    group, metric, pct = parts[0], parts[1], parts[2]
                    reset = parts[3] if len(parts) >= 4 and not parts[3].startswith("1970-") else ""
                    suffix = f"（重置: {reset}）" if reset else ""
                    lines.append(f"• {group} | {metric}: {pct}{suffix}")
                elif raw.strip():
                    lines.append(f"• {raw.strip()}")
            return "\n".join(lines)
        return out or err or f"{cli_cmd} 无返回内容。"

    async def _handle_quick_command(self, msg: OfficialQQMessage) -> str | None:
        raw = msg.text.strip()
        if not raw:
            return None
        parts = raw.split(None, 1)
        head = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        backend_lbl = self.acp.backend_display_name_for(msg.user_openid)
        if head in ("/help", "help", "帮助"):
            if self.acp.use_codex_for(msg.user_openid):
                usage_line = "• /usage — 查看当前 Codex 订阅额度与会话上下文占用\n"
            elif self.acp.supports_usage_cli_for(msg.user_openid):
                usage_line = "• /usage — 查看当前 AGY 模型配额\n"
            else:
                usage_line = "• /usage — 查看当前会话上下文占用（DSH）\n"
            steer_note = "（对话中途随时可发消息插话引导）" if self.acp.supports_steering_for(msg.user_openid) else ""
            return (
                f"🎮 MochiPaw × {backend_lbl} 通用 Agent 助手\n"
                f"直接发自然语言即可控制模拟器、搜 PRTS 作业并自动抄作业{steer_note}！\n\n"
                "快捷指令（秒回不耗模型）：\n"
                "• /backend [agy|dsh|codex|default] — 查看或热切换 Agent 后端（AGY / DSH / Codex）\n"
                f"• /model [序号|模型名|default] — 查看或热切换 {backend_lbl} 模型\n"
                "• /effort [选项|default] — 调整推理深度\n"
                "• /stream [on|off] — 开关 QQ 原生打字机流式回复\n"
                "• /md [auto|native|image|text] — 切换 QQ Markdown 渲染模式\n"
                f"{usage_line}"
                f"• /status — 查看后台挂机任务与 {backend_lbl} 会话状态\n"
                f"• /stop — 立即中止当前后台 MAA 任务及正在运行的 {backend_lbl} 轮次\n"
                "• /restart [force] — 优雅重启本服务（仅白名单管理员）\n"
                "• /version [agy|dsh|codex] — 检查 MochiPaw、AGY、DSH 与 Codex 版本及可用更新\n"
                "• /update [check|agy|dsh|codex|cli|force] — 一键更新本服务或外部 Agent CLI（仅白名单管理员）\n"
                "• /compact — 压缩当前上下文以恢复秒回速度\n"
                "• /autocompact [on|off|now] — 设置趁热缓存自动压缩（高占用空闲自动瘦身）\n"
                f"• /new — 开启全新 {backend_lbl} 对话（清除上下文）\n"
                "• /help — 显示本帮助"
            )
        if head in ("/backend", "/agent", "切换后端"):
            return await self._handle_backend_command(msg.user_openid, rest)
        if head in ("/checkupdate", "/version", "/versions", "检查更新"):
            return await self._handle_check_updates_command(msg.user_openid, rest)
        if head in ("/restart", "重启"):
            return await self._handle_restart_command(msg, rest)
        if head in ("/update", "更新服务"):
            return await self._handle_update_command(msg, rest)
        if head in ("/model", "/models"):
            return await self._handle_model_command(msg.user_openid, rest)
        if head == "/effort":
            return await self._handle_effort_command(msg.user_openid, rest)
        if head in ("/autocompact", "/auto-compact", "/ac", "自动压缩"):
            return await self._handle_autocompact_command(msg.user_openid, rest)
        if head in ("/stream", "/streaming"):
            arg_st = rest.strip().lower()
            if not arg_st:
                cur_on = "开启" if self.qq.effective_streaming_enabled else "关闭"
                sup = self.qq.stream_messages_supported
                sup_str = "已支持" if sup is True else ("平台未开放（已自动降级）" if sup is False else "待首次探测")
                return (
                    f"⚡ QQ 原生流式回复：当前{cur_on}（接口状态：{sup_str}）\n"
                    "发送 /stream on 开启打字机流式输出，发送 /stream off 改为整段回复。"
                )
            if arg_st in ("on", "1", "true", "开", "开启"):
                self.qq.set_streaming_enabled(True)
                return "✅ 已开启 QQ 原生流式回复（将在下次回复时实时打字机输出，若平台不支持会自动降级）。"
            if arg_st in ("off", "0", "false", "关", "关闭"):
                self.qq.set_streaming_enabled(False)
                return "✅ 已关闭 QQ 流式回复，改为整段 Markdown / 卡片图回复。"
            return "⚠️ 参数无效，请使用：/stream on 或 /stream off"
        if head in ("/md", "/markdown"):
            arg_md = rest.strip().lower()
            if not arg_md:
                nat = self.qq.native_markdown_supported
                nat_str = "已支持" if nat is True else ("平台未开放（已自动降级）" if nat is False else "待首次探测")
                return (
                    f"📝 当前 Markdown 渲染模式：{self.qq.effective_markdown_mode}（原生 msg_type=2：{nat_str}）\n"
                    "可选模式：\n"
                    "• /md auto — 优先原生 Markdown；无权限时富格式自动出高清卡片图，短句走美化纯文本\n"
                    "• /md native — 优先原生 Markdown，无权限退回美化纯文本\n"
                    "• /md image — 富格式（标题/表格/代码块）直接渲染成高清卡片图\n"
                    "• /md text — 全部转为去星号的美化纯文本"
                )
            if arg_md not in ("auto", "native", "image", "text"):
                return "⚠️ 不支持的模式，请使用：/md auto | native | image | text"
            self.qq.set_markdown_mode(arg_md)
            return f"✅ Markdown 渲染模式已切换为：{arg_md}"
        if head in ("/usage", "/credits"):
            return await self._handle_usage_command(msg.user_openid, head)
        if head in ("/status", "状态"):
            active = self.task_manager.active_task()
            recent = self.task_manager.list_recent(limit=2)
            conv_id = self.acp.get_conversation_id(msg.user_openid) or "（尚未创建）"
            keep_mode = "常驻热启动" if int(self.config.acp_bridge.idle_timeout_seconds) < 0 else f"空闲 {self.config.acp_bridge.idle_timeout_seconds}s 休眠"
            if self.acp.use_codex_for(msg.user_openid):
                proto_label = "App Server 随时插话"
            elif self.acp.use_acp_for(msg.user_openid):
                proto_label = "ACP 随时插话" if self.acp.supports_steering_for(msg.user_openid) else "ACP 顺序执行"
            else:
                proto_label = "stream-json"
            warm = f"热进程在线（{proto_label} / {keep_mode}）" if self.acp.is_process_warm(msg.user_openid) else f"待命（{proto_label} / {keep_mode}）"
            cur_model_raw = self.acp.effective_model(msg.user_openid)
            cur_model = _format_model_slug_hint(cur_model_raw) if cur_model_raw else f"{backend_lbl} 默认"
            cur_effort = self.acp.effective_effort(msg.user_openid) or "默认"
            stream_lbl = "开启" if self.qq.effective_streaming_enabled else "关闭"
            persona_lbl = self.acp.active_persona_label(msg.user_openid)
            ctx_usage = self.acp.get_context_usage(msg.user_openid)
            lines = [
                f"🧠 {backend_lbl} 会话: {warm} | ID={conv_id[:12]}",
                f"🤖 当前模型: {cur_model} | 推理深度: {cur_effort} | 流式: {stream_lbl} | Markdown: {self.qq.effective_markdown_mode}",
            ]
            if ctx_usage:
                used, size = ctx_usage
                pct = (used / size * 100.0) if size > 0 else 0.0
                lines.append(f"📐 上下文占用: {used:,} / {size:,} tokens ({pct:.1f}%)")
            ac_state = "开启" if self.is_auto_compact_enabled(msg.user_openid) else "关闭"
            pending_ac = self._auto_compact_tasks.get(msg.user_openid)
            if pending_ac is not None and not pending_ac.done():
                ac_state += "（已排期等待空闲）"
            lines.append(f"🧹 自动压缩: {ac_state}")
            if persona_lbl:
                lines.append(f"🎭 当前人设: {persona_lbl}")
            lines.append(
                f"🔄 自动回调计数: {self._auto_callback_counts.get(msg.user_openid, 0)}/{self.config.acp_bridge.max_auto_callbacks}"
            )
            if active:
                lines.append(f"⚙️ 运行中任务: [{active.task_id}] {active.name} ({active.status.value})")
            else:
                lines.append("⚙️ 运行中任务: 无")
            if recent:
                last = recent[0]
                lines.append(f"🕘 最近任务: [{last['task_id']}] {last['name']} -> {last['status']}")
            return "\n".join(lines)
        if head in ("/stop", "停止"):
            self.cancel_pending_auto_compact(msg.user_openid)
            aborted_acp = await self.acp.abort(msg.user_openid)
            stopped_task, task_msg = await self.task_manager.cancel_task()
            self._auto_callback_counts[msg.user_openid] = 0
            parts_msg = []
            if stopped_task:
                parts_msg.append(task_msg)
            if aborted_acp:
                parts_msg.append("已中止当前运行中的对话轮次。")
            if not parts_msg:
                parts_msg.append("当前没有正在运行的后台任务或推理轮次。")
            return "⏹️ " + " ".join(parts_msg)
        if head in ("/new", "/reset", "新对话"):
            self.cancel_pending_auto_compact(msg.user_openid)
            await self.acp.reset(msg.user_openid)
            self._auto_callback_counts[msg.user_openid] = 0
            return f"✨ 已重置你的 {backend_lbl} 对话上下文，下一条消息将开启全新会话。"
        return None

    async def _handle_qq_message(self, msg: OfficialQQMessage) -> None:
        self._last_active_openid = msg.user_openid
        logger.info("QQ C2C from %s: %s (attachments=%d)", msg.user_openid, msg.text[:100], len(msg.attachment_paths))

        quick = await self._handle_quick_command(msg)
        if quick is not None:
            await self.qq.send_c2c_text(msg.user_openid, quick, reply_msg_id=msg.msg_id)
            if self._pending_restart_trigger:
                self._pending_restart_trigger = False
                asyncio.create_task(self._finalize_restart(), name="agy-qq:trigger_restart")
            return

        # Every fresh user message resets the auto-callback circuit breaker & cancels pending auto-compact
        self._auto_callback_counts[msg.user_openid] = 0
        self.cancel_pending_auto_compact(msg.user_openid)

        # If the user sent only rejected attachments (no text and no valid attachments),
        # reply directly with the reason instead of silently dropping or wasting an AI turn.
        if not msg.text and not msg.attachments and not msg.attachment_paths and msg.skipped_attachments:
            lines = ["⚠️ 收到你发送的附件，但未能接收："]
            for item in msg.skipped_attachments:
                lines.append(f"• {item}")
            await self.qq.send_c2c_text(msg.user_openid, "\n".join(lines), reply_msg_id=msg.msg_id)
            return

        prompt_parts: list[str] = []
        if msg.text:
            prompt_parts.append(msg.text)
        prompt_parts.extend(format_inbound_attachment_notes(msg))
        prompt = "\n".join(prompt_parts).strip()
        if not prompt:
            return

        await self._run_agy_turn_and_reply(
            user_openid=msg.user_openid,
            prompt=prompt,
            reply_msg_id=msg.msg_id,
            reply_event_id=msg.event_id,
            is_callback=False,
        )

    async def _on_background_task_finished(self, record: TaskRecord, awaited_by_waiter: bool) -> None:
        openid = str(record.metadata.get("qq_openid") or self._active_turn_openid or self._last_active_openid or "").strip()
        if not openid:
            logger.info("Background task %s finished but no QQ openid is bound; skipping callback.", record.task_id)
            return

        settlement_path = str(record.metadata.get("settlement_screenshot_path") or "").strip()

        # 1. Re-entrancy guard: if AGY was already awaiting this exact task via task_wait, do NOT duplicate wake!
        if awaited_by_waiter or self.task_manager.was_finished_observed_by_waiter(record.task_id):
            logger.info(
                "Task %s finished while awaited/observed by task_wait; skipping reverse-wakeup.",
                record.task_id,
            )
            return

        # 2. If task was explicitly cancelled (e.g. /stop), don't reverse-wake AGY
        if record.status == TaskStatus.CANCELLED:
            logger.info("Task %s was cancelled; skipping reverse-wakeup.", record.task_id)
            return

        # 3. Wait for any in-flight AGY turn on this user to release its lock first, then re-check if task_wait observed it!
        lock = self._lock_for(openid)
        async with lock:
            if self.task_manager.was_finished_observed_by_waiter(record.task_id):
                logger.info(
                    "Task %s was already observed by task_wait before turn ended; skipping reverse-wakeup.",
                    record.task_id,
                )
                return

            # 4. Direct-push fallback if reverse-wakeup is disabled or circuit breaker tripped
            count = self._auto_callback_counts.get(openid, 0)
            limit = max(0, int(self.config.acp_bridge.max_auto_callbacks))
            if not self.config.acp_bridge.reverse_wakeup_enabled or count >= limit:
                reason = "已触发连续自动回调熔断保护" if count >= limit and self.config.acp_bridge.reverse_wakeup_enabled else "反向回调已关闭"
                summary_msg = (
                    f"📢 后台任务完成（{reason}，直接汇报）：\n"
                    f"{record.result_summary or record.error or record.status.value}"
                )
                try:
                    await self.qq.send_c2c_text(openid, summary_msg)
                    if settlement_path and Path(settlement_path).is_file():
                        await self.qq.send_c2c_image_file(openid, settlement_path)
                except Exception as exc:
                    logger.warning("Direct fallback notification failed for %s: %s", record.task_id, exc)
                return

            # 5. Reverse-wake AGY on the same conversation_id to inspect screenshot & decide next step!
            self._auto_callback_counts[openid] = count + 1
            elapsed = 0.0
            if record.started_at is not None and record.finished_at is not None:
                elapsed = record.finished_at - record.started_at

            callback_lines = [
                "[系统后台任务完成回调]",
                f"- 任务 ID: {record.task_id}",
                f"- 任务名称: {record.name}",
                f"- 最终状态: {record.status.value}（耗时 {elapsed:.1f}s）",
                f"- 执行摘要: {record.result_summary or '无'}",
            ]
            if "maa_ok" in record.metadata:
                callback_lines.append(f"- MaaCore 判定成功: {bool(record.metadata['maa_ok'])}")
            gui_log_summary = str(record.metadata.get("gui_log_summary") or "").strip()
            if gui_log_summary:
                callback_lines.append(f"- MAA gui.log 摘要: {gui_log_summary}")
            if record.error:
                callback_lines.append(f"- 异常信息: {record.error}")
            ocr_texts = record.metadata.get("settlement_ocr_texts")
            if isinstance(ocr_texts, list) and ocr_texts:
                callback_lines.append(f"- 结算画面 OCR: {' | '.join(str(t) for t in ocr_texts[:20])}")
            if settlement_path:
                callback_lines.append(f"- 结算截图路径: {settlement_path}")
            callback_lines.append(f"- 当前连续自动回调次数: {count + 1}/{limit}")
            callback_lines.append(
                "\n请你处理本次后台回调：\n"
                "1. 优先根据 MaaCore 判定结果与「结算画面 OCR」判断是否成功通关；仅在 MAA 报错/异常、OCR 不明确或需要确认星级/异常弹窗时才用 read_file 查看结算截图（避免无谓塞图进上下文）；\n"
                "2. 如果任务失败且用户此前要求自动重试或连推后续关卡，可查阅日志/换作业或继续下一关；\n"
                "3. 如果已全部完成或需要用户确认，请给出简洁清晰的中文汇报（如需把特定截图发给用户可调用 qq_send_image，否则若未发起新后台任务，系统也会自动附带本次结算截图）。"
            )
            callback_prompt = "\n".join(callback_lines)

            logger.info(
                "Reverse-waking AGY for openid=%s on task=%s (%s), callback=%d/%d",
                openid,
                record.task_id,
                record.status.value,
                count + 1,
                limit,
            )
            await self._execute_locked_agy_turn(
                user_openid=openid,
                prompt=callback_prompt,
                reply_msg_id=None,
                is_callback=True,
                settlement_path=settlement_path,
            )

    async def _run_agy_turn_and_reply(
        self,
        user_openid: str,
        prompt: str,
        reply_msg_id: str | None = None,
        reply_event_id: str = "",
        is_callback: bool = False,
        settlement_path: str = "",
    ) -> None:
        # In ACP mode, user messages steer the live conversation immediately without waiting on a per-user lock;
        # wait politely only if a short auto-compact is currently in flight, or when steering isn't supported.
        if (
            self.acp.supports_steering_for(user_openid)
            and not is_callback
            and user_openid not in self._auto_compact_running
        ):
            await self._execute_locked_agy_turn(
                user_openid=user_openid,
                prompt=prompt,
                reply_msg_id=reply_msg_id,
                reply_event_id=reply_event_id,
                is_callback=False,
                settlement_path=settlement_path,
                allow_steer=True,
            )
            return

        lock = self._lock_for(user_openid)
        async with lock:
            await self._execute_locked_agy_turn(
                user_openid=user_openid,
                prompt=prompt,
                reply_msg_id=reply_msg_id,
                reply_event_id=reply_event_id,
                is_callback=is_callback,
                settlement_path=settlement_path,
                allow_steer=False,
            )

    async def _execute_locked_agy_turn(
        self,
        user_openid: str,
        prompt: str,
        reply_msg_id: str | None = None,
        reply_event_id: str = "",
        is_callback: bool = False,
        settlement_path: str = "",
        allow_steer: bool = True,
    ) -> None:
        self._active_turn_token += 1
        my_token = self._active_turn_token
        self._active_turn_openid = user_openid
        self._turn_user_images = []
        self._turn_explicit_image_sent = False
        seen_tools: list[str] = []
        hint_task: asyncio.Task[None] | None = None

        stream = (
            self.qq.open_c2c_stream(user_openid, reply_msg_id=reply_msg_id, event_id=reply_event_id)
            if (not is_callback and self.qq.can_stream_c2c(user_openid, reply_msg_id))
            else None
        )

        async def _on_step(su: dict[str, Any]) -> None:
            tname = su.get("tool_name")
            if isinstance(tname, str) and tname and tname not in seen_tools:
                seen_tools.append(tname)

        async def _on_text(_delta: str, full_text: str) -> None:
            if stream is not None and self._active_turn_token == my_token:
                await stream.update(full_text)

        hint_delay = int(self.config.acp_bridge.progress_hint_seconds)
        if not is_callback and hint_delay > 0:
            async def _send_progress_hint() -> None:
                try:
                    await asyncio.sleep(hint_delay)
                    if self._active_turn_token != my_token:
                        return
                    if stream is not None and stream.has_sent_chunks:
                        return
                    if seen_tools:
                        tools_str = "、".join(seen_tools[-3:])
                        txt = f"（处理中：{tools_str}…）"
                    else:
                        txt = "（还在看，马上回来…）"
                    await self.qq.send_c2c_text(user_openid, txt, reply_msg_id=reply_msg_id)
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.debug("Progress hint send skipped: %s", exc)

            hint_task = asyncio.create_task(_send_progress_hint(), name=f"qq:hint:{user_openid[:8]}")

        try:
            result = await self.acp.ask(
                user_openid,
                prompt,
                allow_steer=allow_steer,
                on_step=_on_step,
                on_text=_on_text if stream is not None else None,
            )
        except asyncio.TimeoutError as exc:
            backend_lbl = self.acp.backend_display_name_for(user_openid)
            detail = str(exc).strip() or f"{backend_lbl} 响应超时"
            logger.warning("%s turn timed out for openid=%s: %s", backend_lbl, user_openid, detail)
            if stream is not None:
                if stream.has_sent_chunks:
                    await stream.complete()
                else:
                    stream.cancel()
            if self._active_turn_token == my_token:
                await self.qq.send_c2c_text(
                    user_openid,
                    f"⏱️ {detail}（已自动中止后台轮次）。\n"
                    "💡 如上下文偏大可发 /compact 或 /new，或用 /effort medium 降低思考档位。",
                    reply_msg_id=reply_msg_id,
                )
            return
        except Exception as exc:
            backend_lbl = self.acp.backend_display_name_for(user_openid)
            logger.exception("%s turn execution failed for openid=%s", backend_lbl, user_openid)
            if stream is not None:
                if stream.has_sent_chunks:
                    await stream.complete()
                else:
                    stream.cancel()
            if self._active_turn_token == my_token:
                await self.qq.send_c2c_text(
                    user_openid,
                    f"⚠️ 唤起 {backend_lbl} 执行失败：{type(exc).__name__}: {exc}",
                    reply_msg_id=reply_msg_id,
                )
            return
        finally:
            if hint_task is not None and not hint_task.done():
                hint_task.cancel()
                try:
                    await hint_task
                except (asyncio.CancelledError, Exception):
                    pass
            is_latest_turn = self._active_turn_token == my_token
            if is_latest_turn:
                queued_images = list(self._turn_user_images)
                explicit_sent = self._turn_explicit_image_sent
                self._turn_user_images = []
                self._active_turn_openid = None
            else:
                queued_images = []
                explicit_sent = False

        # Yield once so any just-spawned on_text task enters stream.update() before we finalize
        if stream is not None:
            await asyncio.sleep(0)

        # If a newer user message steered/took over this turn mid-flight, close any open bubble cleanly & retire
        if result.superseded or not is_latest_turn:
            if stream is not None:
                if stream.has_sent_chunks:
                    await stream.complete()
                else:
                    stream.cancel()
            logger.debug("Turn token=%d superseded by newer steering message; suppressing reply.", my_token)
            return

        # If explicitly cancelled via /stop, close any open stream bubble cleanly & stay silent
        if result.cancelled:
            if stream is not None:
                if stream.has_sent_chunks:
                    await stream.complete()
                else:
                    stream.cancel()
            logger.debug("Turn token=%d cancelled by user; suppressing reply.", my_token)
            return

        # Bind newly started background task (if any) to this user_openid for future reverse-wakeup
        active = self.task_manager.active_task()
        if active is not None:
            active.metadata["qq_openid"] = user_openid

        reply_text = result.response
        if not result.ok:
            err_part = result.error or f"status={result.status}"
            reply_text = f"⚠️ 执行出现异常（{err_part}）\n{reply_text}".strip()
        elif not reply_text and prompt.strip().lower().startswith("/compact"):
            reply_text = "✅ 上下文已压缩完成，现在可以继续轻快对话啦！"

        streamed_delivered = False
        if stream is not None:
            if result.ok and reply_text:
                streamed_delivered = await stream.complete(reply_text)
            else:
                if stream.has_sent_chunks:
                    await stream.complete()
                else:
                    stream.cancel()

        if reply_text and not streamed_delivered:
            try:
                await self.qq.send_c2c_markdown(user_openid, reply_text, reply_msg_id=reply_msg_id)
            except Exception as exc:
                logger.warning("Failed to send AGY reply to QQ openid=%s: %s", user_openid, exc)

        # Push any screenshots requested via screen_capture(send_to_qq=True)
        for idx, img in enumerate(queued_images):
            try:
                ext = "png" if "png" in img.mime_type.lower() else "jpg"
                await self.qq.send_c2c_image(
                    user_openid,
                    img.data,
                    filename=f"screen_{idx + 1}.{ext}",
                    reply_msg_id=reply_msg_id,
                )
                explicit_sent = True
            except Exception as exc:
                logger.warning("Failed to send queued QQ image #%d: %s", idx + 1, exc)

        # On background callback completion, auto-attach settlement screenshot if AGY didn't push one
        # and didn't launch a subsequent background task
        if is_callback and settlement_path and not explicit_sent and active is None:
            p = Path(settlement_path)
            if p.is_file():
                try:
                    await self.qq.send_c2c_image_file(user_openid, p, reply_msg_id=reply_msg_id)
                except Exception as exc:
                    logger.warning("Failed to auto-send settlement screenshot %s: %s", p, exc)

        if result.ok:
            if prompt.strip().lower().startswith("/compact"):
                ckey = self._auto_compact_cooldown_key(user_openid)
                self._auto_compact_last_at[ckey] = time.monotonic()
            else:
                self._schedule_auto_compact(user_openid, my_token)


AgyQQBridgeService = AcpQQBridgeService
