from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from mochipaw import __version__
from mochipaw.bot.channel import MessageChannel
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
from mochipaw.bridge.commands import (
    BridgeCommandsMixin,
    _format_auto_compact_notice,
    _format_model_slug_hint,
    _format_tokens_compact,
)
from mochipaw.bridge.lifecycle import (
    RestartNotice,
    cleanup_stale_managed_pids,
    find_git_repo_root,
    get_git_head_info,
    pop_restart_notice,
)
from mochipaw.bridge.plugin_installer import install_agy_plugin
from mochipaw.config import AppConfig
from mochipaw.core.registry import ToolRegistry, ToolSpec
from mochipaw.core.task_manager import TaskManager, TaskRecord, TaskStatus
from mochipaw.core.types import ImageAttachment, SessionContext, ToolResult
from mochipaw.games.arknights.plugin import ArknightsPlugin

if TYPE_CHECKING:
    from mochipaw.bridge.cli_updater import CliCheckResult, CliUpdateResult
    from mochipaw.bridge.lifecycle import GitUpdateResult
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


class AcpQQBridgeService(BridgeCommandsMixin):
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
        channel: MessageChannel | None = None,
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
        self.channel: MessageChannel = (
            channel
            if channel is not None
            else QQOfficialBotClient(config=config.qq_official, on_message=self._handle_qq_message)
        )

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
    def qq(self) -> MessageChannel:
        """Backward-compatible alias for `self.channel`."""
        return self.channel

    @qq.setter
    def qq(self, value: MessageChannel) -> None:
        self.channel = value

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
            await self.channel.send_c2c_local_file(openid, resolved, filename=display_name, caption=caption)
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
        await self.channel.send_c2c_image_file(openid, path, caption=caption)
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
                    await self.channel.send_c2c_text(openid, text)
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
            if not self.config.acp_bridge.agy_plugin_sync:
                logger.info("Post-update AGY plugin sync skipped (agy_plugin_sync=false).")
            else:
                try:
                    if self._plugin_sync_override is not None:
                        self._plugin_sync_override()
                    elif self.acp.requires_plugin_sync and not self.config.arknights.mock_mode:
                        install_agy_plugin(config=self.config, config_path=self._config_path, mode="http")
                except Exception as exc:
                    logger.warning("Post-update plugin sync skipped: %s", exc)

        await self.registry.startup_all()
        await self.mcp_server.start()
        self.acp.set_mcp_endpoint(
            f"http://{self.config.acp_bridge.mcp_host}:{self.mcp_server.bound_port}{self.config.acp_bridge.mcp_path}",
            self.config.acp_bridge.mcp_token,
        )
        self.channel.start_background()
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
            await self.channel.send_c2c_text(notice.openid, "\n".join(lines))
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

    async def stop(self) -> None:
        logger.info("Shutting down AcpQQBridgeService...")
        self._shutdown_event.set()
        self.cancel_pending_auto_compact()
        await self.channel.close()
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
                    await self.channel.send_c2c_text(openid, notice)
                except Exception as exc:
                    logger.warning("Failed to send auto-compact notice to %s: %s", openid, exc)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("Warm-cache auto-compact task error for %s: %s", openid, exc)
        finally:
            if me is not None and self._auto_compact_tasks.get(openid) is me:
                self._auto_compact_tasks.pop(openid, None)

    async def handle_inbound_message(self, msg: OfficialQQMessage) -> None:
        """Dispatch an inbound message from an external `MessageChannel` implementation."""
        await self._handle_qq_message(msg)

    async def _handle_qq_message(self, msg: OfficialQQMessage) -> None:
        self._last_active_openid = msg.user_openid
        logger.info("QQ C2C from %s: %s (attachments=%d)", msg.user_openid, msg.text[:100], len(msg.attachment_paths))

        quick = await self._handle_quick_command(msg)
        if quick is not None:
            await self.channel.send_c2c_text(msg.user_openid, quick, reply_msg_id=msg.msg_id)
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
            await self.channel.send_c2c_text(msg.user_openid, "\n".join(lines), reply_msg_id=msg.msg_id)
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
                    await self.channel.send_c2c_text(openid, summary_msg)
                    if settlement_path and Path(settlement_path).is_file():
                        await self.channel.send_c2c_image_file(openid, settlement_path)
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
            self.channel.open_c2c_stream(user_openid, reply_msg_id=reply_msg_id, event_id=reply_event_id)
            if (not is_callback and self.channel.can_stream_c2c(user_openid, reply_msg_id))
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
                    await self.channel.send_c2c_text(user_openid, txt, reply_msg_id=reply_msg_id)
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
                await self.channel.send_c2c_text(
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
                await self.channel.send_c2c_text(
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
                await self.channel.send_c2c_markdown(user_openid, reply_text, reply_msg_id=reply_msg_id)
            except Exception as exc:
                logger.warning("Failed to send AGY reply to QQ openid=%s: %s", user_openid, exc)

        # Push any screenshots requested via screen_capture(send_to_qq=True)
        for idx, img in enumerate(queued_images):
            try:
                ext = "png" if "png" in img.mime_type.lower() else "jpg"
                await self.channel.send_c2c_image(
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
                    await self.channel.send_c2c_image_file(user_openid, p, reply_msg_id=reply_msg_id)
                except Exception as exc:
                    logger.warning("Failed to auto-send settlement screenshot %s: %s", p, exc)

        if result.ok:
            if prompt.strip().lower().startswith("/compact"):
                ckey = self._auto_compact_cooldown_key(user_openid)
                self._auto_compact_last_at[ckey] = time.monotonic()
            else:
                self._schedule_auto_compact(user_openid, my_token)


AgyQQBridgeService = AcpQQBridgeService
