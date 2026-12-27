from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from mochipaw import __version__
from mochipaw.bot.channel import MessageChannel
from mochipaw.bot.qq_official import (
    IMAGE_EXTENSIONS,
    GroupPassiveReplyExpiredError,
    InboundAttachment,
    OfficialQQMessage,
    OutboundFileError,
    QQOfficialBotClient,
    format_file_size,
    resolve_outbound_file,
    sanitize_inbound_filename,
)
from mochipaw.bridge.acp_runner import AcpRunner
from mochipaw.bridge.cleanup import run_runtime_temp_cleanup
from mochipaw.bridge.commands import (
    BridgeCommandsMixin,
    _format_auto_compact_notice,
    _format_model_slug_hint,
    _format_tokens_compact,
    is_quick_command_text,
)
from mochipaw.bridge.lifecycle import (
    RestartNotice,
    cleanup_stale_managed_pids,
    find_git_repo_root,
    get_git_head_info,
    pop_restart_notice,
)
from mochipaw.bridge.plugin_installer import install_agy_plugin
from mochipaw.bridge.shared_fs import (
    SharedFSError,
    shared_delete,
    shared_list,
    shared_read,
    shared_write,
)
from mochipaw.config import AppConfig
from mochipaw.core.plugin import MochiPlugin
from mochipaw.core.plugin_loader import load_configured_plugins
from mochipaw.core.registry import ToolRegistry, ToolSpec
from mochipaw.core.task_manager import TaskManager, TaskRecord, TaskStatus
from mochipaw.core.types import ImageAttachment, SessionContext, ToolResult

if TYPE_CHECKING:
    from mochipaw.bridge.cli_updater import CliCheckResult, CliUpdateResult
    from mochipaw.bridge.lifecycle import GitUpdateResult
from mochipaw.game_hub.client import GameHubClient
from mochipaw.mcp.server import MCPProtocolHandler, StreamableHTTPMCPServer
from mochipaw.room.client import RoomClient
from mochipaw.room.models import DispatchJob

logger = logging.getLogger(__name__)


@dataclass
class _ActiveRoomJobState:
    room_id: str
    turn_id: str
    job_id: str
    session_key: str
    supports_steering: bool
    seen_supplement_seq: int = 0
    pending_supplements: list[tuple[int, str]] = field(default_factory=list)
    supplement_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: bool = False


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
        room_client: RoomClient | None = None,
        game_client: GameHubClient | None = None,
    ) -> None:
        self.config = config
        self.config.ensure_directories()
        self._config_path = Path(config_path)
        self._repo_dir = Path(repo_dir).resolve() if repo_dir is not None else find_git_repo_root(config.acp_bridge.workdir or Path.cwd())
        _head_short, _ = get_git_head_info(self._repo_dir)
        self._startup_commit: str = "" if (not _head_short or _head_short == "unknown") else _head_short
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
        for plugin in load_configured_plugins(config, self.task_manager):
            self.registry.register_plugin(plugin)

        cmd_override = acp_command_override if acp_command_override is not None else agy_command_override
        extra_writable: list[str] = []
        if (config.runtime.shared_dir or "").strip():
            extra_writable.append(config.runtime.shared_dir)
        self.acp = AcpRunner(
            config=config.acp_bridge,
            command_override=cmd_override,
            command_overrides_by_backend=acp_command_overrides,
            agy_brain_roots=agy_brain_roots,
            extra_writable_roots=extra_writable,
            extra_external_mcp_servers=config.effective_external_mcp_servers(),
        )
        self._local_rules_text: str = self.registry.combined_rules_text()
        self.acp.set_rules_text(self._local_rules_text)
        self.channel: MessageChannel = (
            channel
            if channel is not None
            else QQOfficialBotClient(
                config=config.qq_official,
                on_message=self._handle_qq_message,
                on_ready=self._on_qq_ready,
                msg_seq_store_path=config.runtime.effective_state_dir() / "qq_msg_seq.json",
            )
        )

        # Active turn routing state (maps MCP side effects back to the triggering QQ user/group)
        self._active_turn_openid: str | None = None
        self._active_turn_group_openid: str | None = None
        self._active_turn_token: int = 0
        self._session_turn_tokens: dict[str, int] = {}
        self._last_active_openid: str | None = (
            config.qq_official.allowed_openids[0] if config.qq_official.allowed_openids else None
        )
        self._last_active_group_openid: str | None = None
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
        self.room_client: RoomClient | None = room_client
        self._room_poll_tasks: list[asyncio.Task[None]] = []
        self._active_room_jobs: dict[str, _ActiveRoomJobState] = {}
        self.game_client: GameHubClient | None = game_client
        self._game_poll_task: asyncio.Task[None] | None = None
        self._game_hub_rules_text: str = ""
        self._game_hub_screenshot_dir: str = (config.game_hub.screenshot_dir or "").strip() if config.game_hub.enabled else ""
        self._game_hub_help_summaries: list[str] = []
        self._last_game_ctx_synced: tuple[str, str, str, str] | None = None
        self._last_game_ctx_ts: float = 0.0
        self._temp_cleanup_task: asyncio.Task[None] | None = None
        self._cached_room_lead_ids: dict[str, str | None] = {}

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
    def ark_plugin(self) -> MochiPlugin | None:
        """Backward-compatible accessor for the optional built-in Arknights plugin."""
        return self.registry.get_plugin("arknights")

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
        outbox_dir = str(Path(self.config.qq_official.outbound_media_dir).expanduser())
        shot_dir = str(Path(self.config.runtime.screenshot_dir).expanduser())
        shared_raw = (self.config.runtime.shared_dir or "").strip()
        shared_hint = f"，跨 Bot 共享交接目录：{Path(shared_raw).expanduser()}" if shared_raw else ""
        sample_file = str(Path(outbox_dir) / "report.pdf")
        self.registry.register(
            ToolSpec(
                name="qq_send_image",
                description="将本机已保存的截图或图片文件直接发送到当前 QQ 会话（私聊或群聊均可）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "image_path": {
                            "type": "string",
                            "description": f"本机图片绝对路径（例如 {shot_dir}\\...）。",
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
                    "发送到当前 QQ 会话（私聊或群聊均可，支持 >5MB 大文件自动分片上传）。出于安全考虑仅允许发送配置目录内的文件"
                    f"（建议先把要发送的文件写入 {outbox_dir}{shared_hint}），并拒绝 .env、config.yaml、私钥等敏感文件。"
                    "发送图片请改用 qq_send_image。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "file_path": {
                            "type": "string",
                            "description": f"本机文件绝对路径（例如 {sample_file}）。",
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
        if shared_raw:
            shared_root_str = str(Path(shared_raw).expanduser())
            self.registry.register(
                ToolSpec(
                    name="shared_list",
                    description=(
                        f"列出跨 Bot 共享交接目录（{shared_root_str}）下的文件与子目录。"
                        "严格限定在共享目录内，所有引擎在受限沙盒下均可调用。"
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "subdir": {
                                "type": "string",
                                "description": "可选，共享目录内的相对子目录路径（留空列出根目录）。",
                            },
                        },
                        "required": [],
                    },
                    handler=self._tool_shared_list,
                )
            )
            self.registry.register(
                ToolSpec(
                    name="shared_read",
                    description=(
                        f"读取跨 Bot 共享交接目录（{shared_root_str}）内的 UTF-8 文本文件。"
                        "严格校验路径防越界，拒绝符号链接及敏感文件名。"
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "共享目录内的相对文件路径（例如 handoff/plan.md）。",
                            },
                            "max_bytes": {
                                "type": "integer",
                                "description": "可选，最大读取字节数（默认 131072）。",
                            },
                        },
                        "required": ["path"],
                    },
                    handler=self._tool_shared_read,
                )
            )
            self.registry.register(
                ToolSpec(
                    name="shared_write",
                    description=(
                        f"在跨 Bot 共享交接目录（{shared_root_str}）内写入或追加 UTF-8 文本文件，"
                        "便于多个 AI 成员在受限沙盒下直接交接文档、代码或草稿。严格禁止越界到其他目录或写入敏感文件名。"
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "共享目录内的相对文件路径（例如 handoff/notes.md，自动创建父目录）。",
                            },
                            "content": {
                                "type": "string",
                                "description": "要写入的 UTF-8 文本内容。",
                            },
                            "overwrite": {
                                "type": "boolean",
                                "description": "可选，文件已存在时是否覆盖（默认 true）。",
                            },
                            "append": {
                                "type": "boolean",
                                "description": "可选，是否改为追加到文件末尾（默认 false）。",
                            },
                        },
                        "required": ["path", "content"],
                    },
                    handler=self._tool_shared_write,
                )
            )
            self.registry.register(
                ToolSpec(
                    name="shared_delete",
                    description=(
                        f"删除跨 Bot 共享交接目录（{shared_root_str}）内的单个普通文件（用于清理临时交接文件，禁止删目录与越界路径）。"
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "要删除的共享目录内相对文件路径。",
                            },
                        },
                        "required": ["path"],
                    },
                    handler=self._tool_shared_delete,
                )
            )

    def _outbound_allowed_roots(self) -> list[Path]:
        qcfg = self.config.qq_official
        raw_roots = [str(r).strip() for r in (qcfg.outbound_allowed_roots or []) if str(r).strip()]
        if not raw_roots:
            raw_roots = [self.config.runtime.data_dir, qcfg.outbound_media_dir]
            shared_raw = (self.config.runtime.shared_dir or "").strip()
            if shared_raw:
                raw_roots.append(shared_raw)
        for gh_dir in (
            (self.config.game_hub.screenshot_dir or "").strip() if self.config.game_hub.enabled else "",
            self._game_hub_screenshot_dir,
        ):
            if gh_dir and gh_dir not in raw_roots:
                raw_roots.append(gh_dir)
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

    @staticmethod
    def _group_kwargs(
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> dict[str, Any]:
        kw: dict[str, Any] = {}
        if group_openid:
            kw["group_openid"] = group_openid
        if allow_active_fallback is not None:
            kw["allow_active_fallback"] = allow_active_fallback
        return kw

    def _room_id_for_group(self, group_openid: str | None) -> str | None:
        if not self.config.room.enabled or not group_openid:
            return None
        rid = (self.config.room.group_bindings.get(group_openid) or "").strip()
        return rid or None

    def _group_openid_for_room(self, room_id: str) -> str:
        for gid, rid in (self.config.room.group_bindings or {}).items():
            if rid == room_id and gid:
                return gid
        return ""

    def _room_member_id(self) -> str:
        explicit = (self.config.room.member_id or "").strip()
        if explicit:
            return explicit
        app_id = (self.config.qq_official.app_id or "").strip()
        if app_id:
            return f"bot_{app_id}"
        return (self.config.acp_bridge.backend or "agent").strip() or "agent"

    def _room_display_name(self) -> str:
        return (self.config.room.display_name or "").strip() or self._room_member_id()

    def _ensure_room_client(self) -> RoomClient | None:
        if not self.config.room.enabled:
            return None
        if self.room_client is None:
            self.room_client = RoomClient(
                self.config.room.hub_url,
                token=self.config.room.token,
            )
        return self.room_client

    def _bound_room_ids(self) -> list[str]:
        room_ids: list[str] = []
        for rid in (self.config.room.group_bindings or {}).values():
            clean_rid = str(rid or "").strip()
            if clean_rid and clean_rid not in room_ids:
                room_ids.append(clean_rid)
        if not room_ids and (self.config.room.default_room_id or "").strip():
            room_ids.append(self.config.room.default_room_id.strip())
        return room_ids

    def _register_payload_for_room(self, room_id: str) -> dict[str, Any]:
        bot_uid = str(getattr(self.channel, "_bot_user_id", "") or "").strip()
        bot_uname = str(getattr(self.channel, "_bot_username", "") or "").strip()
        aliases = [str(a).strip() for a in (self.config.room.aliases or []) if str(a).strip()]
        if bot_uname:
            folded = {a.casefold() for a in aliases}
            if bot_uname.casefold() not in folded:
                aliases.append(bot_uname)
        return {
            "member_id": self._room_member_id(),
            "display_name": self._room_display_name(),
            "role": self.config.room.role,
            "aliases": aliases,
            "relay_mode": self.config.room.relay_mode,
            "group_openid": self._group_openid_for_room(room_id),
            "bot_user_id": bot_uid,
            "allow_active_fallback": bool(self.config.qq_official.group_allow_active_fallback),
        }

    async def _on_qq_ready(self) -> None:
        """Refresh RoomHub registration once QQ READY populates `bot_user_id` and `bot_username`."""
        client = self._ensure_room_client()
        if client is None:
            return
        for rid in self._bound_room_ids():
            try:
                await client.register(rid, self._register_payload_for_room(rid))
            except Exception as exc:
                logger.debug("Deferred RoomHub re-register after READY failed for room=%s: %s", rid, exc)

    def _game_hub_caller_id(self) -> str:
        return self.config.effective_game_hub_caller_id()

    def _ensure_game_client(self) -> GameHubClient | None:
        if self.game_client is not None:
            return self.game_client
        gh = self.config.game_hub
        if not gh.enabled or not (gh.url or "").strip():
            return None
        tok = (gh.token or "").strip()
        self.game_client = GameHubClient(hub_url=gh.url.strip(), token=tok)
        return self.game_client

    def _apply_game_hub_meta(self, meta: dict[str, Any]) -> None:
        if not isinstance(meta, dict):
            return
        shot_dir = str(meta.get("screenshot_dir") or "").strip()
        if shot_dir:
            self._game_hub_screenshot_dir = shot_dir
        raw_helps = meta.get("help_summaries")
        if isinstance(raw_helps, list):
            self._game_hub_help_summaries = [str(x).strip() for x in raw_helps if str(x or "").strip()]
        remote_rules = str(meta.get("rules_text") or "").strip()
        self._game_hub_rules_text = remote_rules
        combined = "\n\n".join(p for p in (self._local_rules_text, remote_rules) if p)
        self.acp.set_rules_text(combined)
        if hasattr(self.acp, "set_remote_rules_text"):
            self.acp.set_remote_rules_text(remote_rules)

    async def _sync_game_hub_context(
        self,
        *,
        session_key: str,
        openid: str = "",
        group_openid: str = "",
        room_id: str = "",
    ) -> None:
        client = self._ensure_game_client()
        if client is None:
            return
        sig = (session_key, openid, group_openid, room_id)
        now = time.monotonic()
        if sig == self._last_game_ctx_synced and (now - self._last_game_ctx_ts) < 15.0:
            return
        try:
            await asyncio.wait_for(
                client.bind_context(
                    self._game_hub_caller_id(),
                    session_key=session_key,
                    openid=openid,
                    group_openid=group_openid,
                    room_id=room_id,
                ),
                timeout=1.5,
            )
            self._last_game_ctx_synced = sig
            self._last_game_ctx_ts = now
        except Exception as exc:
            logger.debug("GameHub context sync skipped: %s", exc)

    async def _on_game_hub_event(self, event: dict[str, Any]) -> None:
        kind = str(event.get("kind") or "").strip().lower()
        ev_openid = str(event.get("qq_openid") or "").strip()
        ev_group = str(event.get("qq_group_openid") or "").strip() or None
        if not ev_openid and not ev_group:
            fb_oid, fb_grp = self._resolve_active_target()
            ev_openid = (fb_oid or "").strip()
            ev_group = fb_grp

        if kind == "progress_notify":
            text = str(event.get("text") or "").strip()
            if text and (ev_openid or ev_group):
                try:
                    await self._send_text(ev_openid, text, group_openid=ev_group)
                except Exception as exc:
                    logger.warning("Failed to forward GameHub progress notify: %s", exc)
            return

        if kind == "send_image":
            img_path = str(event.get("image_path") or "").strip()
            if img_path and Path(img_path).is_file() and (ev_openid or ev_group):
                try:
                    await self._send_image_file(ev_openid, img_path, group_openid=ev_group)
                    self._turn_explicit_image_sent = True
                except Exception as exc:
                    logger.warning("Failed to forward GameHub image %s: %s", img_path, exc)
            return

        if kind != "task_finished":
            return

        task_dict = event.get("task") if isinstance(event.get("task"), dict) else {}
        task_id = str(task_dict.get("task_id") or "").strip()
        task_name = str(task_dict.get("name") or "后台游戏任务").strip()
        status_str = str(task_dict.get("status") or "").strip().lower()
        elapsed = float(task_dict.get("elapsed_seconds") or 0.0)
        result_summary = str(task_dict.get("result_summary") or "").strip()
        error_txt = str(task_dict.get("error") or "").strip()
        settlement_path = str(event.get("settlement_screenshot_path") or "").strip()
        awaited_by_waiter = bool(event.get("awaited_by_waiter"))

        if not ev_openid and not ev_group:
            logger.info("Remote GameHub task %s finished without QQ target; skipping callback.", task_id)
            return
        if awaited_by_waiter:
            logger.info("Remote GameHub task %s was observed by task_wait; skipping reverse-wakeup.", task_id)
            return
        if status_str == TaskStatus.CANCELLED.value:
            logger.info("Remote GameHub task %s was cancelled; skipping reverse-wakeup.", task_id)
            return

        room_id = str(event.get("room_id") or "").strip()
        session_key = str(event.get("qq_session_key") or "").strip() or (
            f"room:{room_id}" if room_id else (f"group:{ev_group}" if ev_group else ev_openid)
        )

        lock = self._lock_for(session_key)
        async with lock:
            count = self._auto_callback_counts.get(session_key, 0)
            limit = max(0, int(self.config.acp_bridge.max_auto_callbacks))
            if not self.config.acp_bridge.reverse_wakeup_enabled or count >= limit:
                reason = "已触发连续自动回调熔断保护" if count >= limit and self.config.acp_bridge.reverse_wakeup_enabled else "反向回调已关闭"
                summary_msg = f"📢 后台游戏任务完成（{reason}，直接汇报）：\n{result_summary or error_txt or status_str}"
                try:
                    await self._send_text(ev_openid, summary_msg, group_openid=ev_group)
                    if settlement_path and Path(settlement_path).is_file():
                        await self._send_image_file(ev_openid, settlement_path, group_openid=ev_group)
                except Exception as exc:
                    logger.warning("Direct fallback notification failed for GameHub task %s: %s", task_id, exc)
                return

            self._auto_callback_counts[session_key] = count + 1
            callback_lines = [
                "[系统后台任务完成回调]",
                f"- 任务 ID: {task_id}",
                f"- 任务名称: {task_name}",
                f"- 最终状态: {status_str}（耗时 {elapsed:.1f}s）",
                f"- 执行摘要: {result_summary or '无'}",
            ]
            for extra_ln in (event.get("extra_lines") or []):
                if str(extra_ln or "").strip():
                    callback_lines.append(str(extra_ln))
            if error_txt:
                callback_lines.append(f"- 异常信息: {error_txt}")
            instructions = str(event.get("instructions") or "").strip()
            if not instructions:
                instructions = (
                    "\n请你处理本次后台回调：\n"
                    "1. 根据任务最终状态、执行摘要与异常信息，给出简洁清晰的中文汇报；\n"
                    "2. 如果用户此前要求继续执行后续步骤或重试，可按需继续推进；\n"
                    "3. 如需把生成的文件或图片发给用户，可调用对应的通道发送工具。"
                )
            callback_lines.append(f"- 当前连续自动回调次数: {count + 1}/{limit}")
            callback_lines.append(instructions)
            callback_prompt = "\n".join(callback_lines)

            logger.info(
                "Reverse-waking ACP for session=%s on GameHub task=%s (%s), callback=%d/%d",
                session_key,
                task_id,
                status_str,
                count + 1,
                limit,
            )
            await self._execute_locked_agy_turn(
                user_openid=ev_openid,
                prompt=callback_prompt,
                reply_msg_id=None,
                is_callback=True,
                settlement_path=settlement_path,
                group_openid=ev_group,
                session_key=session_key,
            )

    def _is_room_lead_candidate(self, room_id: str) -> bool:
        cached = self._cached_room_lead_ids.get(room_id)
        if cached:
            return cached == self._room_member_id()
        return (self.config.room.role or "member").strip().lower() == "lead"

    def _resolve_session_key(self, msg: OfficialQQMessage) -> str:
        if msg.chat_type == "group" and msg.group_openid:
            rid = self._room_id_for_group(msg.group_openid)
            if rid:
                return f"room:{rid}"
            return f"group:{msg.group_openid}"
        return msg.user_openid

    def _resolve_active_target(self) -> tuple[str | None, str | None]:
        if self._active_turn_openid or self._active_turn_group_openid:
            return self._active_turn_openid, self._active_turn_group_openid
        return self._last_active_openid, self._last_active_group_openid

    async def _send_text(
        self,
        user_openid: str,
        text: str,
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> Any:
        return await self.channel.send_c2c_text(
            user_openid,
            text,
            reply_msg_id=reply_msg_id,
            **self._group_kwargs(group_openid, allow_active_fallback),
        )

    async def _send_markdown(
        self,
        user_openid: str,
        text: str,
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> str:
        return await self.channel.send_c2c_markdown(
            user_openid,
            text,
            reply_msg_id=reply_msg_id,
            **self._group_kwargs(group_openid, allow_active_fallback),
        )

    async def _send_image(
        self,
        user_openid: str,
        image_bytes: bytes,
        filename: str = "screenshot.jpg",
        caption: str = "",
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> Any:
        return await self.channel.send_c2c_image(
            user_openid,
            image_bytes,
            filename=filename,
            caption=caption,
            reply_msg_id=reply_msg_id,
            **self._group_kwargs(group_openid, allow_active_fallback),
        )

    async def _send_image_file(
        self,
        user_openid: str,
        file_path: str | Path,
        caption: str = "",
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> Any:
        return await self.channel.send_c2c_image_file(
            user_openid,
            file_path,
            caption=caption,
            reply_msg_id=reply_msg_id,
            **self._group_kwargs(group_openid, allow_active_fallback),
        )

    async def _send_local_file(
        self,
        user_openid: str,
        file_path: str | Path,
        filename: str = "",
        caption: str = "",
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> Any:
        return await self.channel.send_c2c_local_file(
            user_openid,
            file_path,
            filename=filename,
            caption=caption,
            reply_msg_id=reply_msg_id,
            **self._group_kwargs(group_openid, allow_active_fallback),
        )

    async def _tool_qq_send_file(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        file_path = str(args.get("file_path") or "").strip()
        filename = str(args.get("filename") or "").strip()
        caption = str(args.get("caption") or "").strip()
        openid, group_openid = self._resolve_active_target()
        if not openid and not group_openid:
            return ToolResult(output={"error": "当前没有关联的 QQ 会话，无法发送文件。"}, is_error=True)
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
            await self._send_local_file(
                openid or "",
                resolved,
                filename=display_name,
                caption=caption,
                group_openid=group_openid,
            )
        except Exception as exc:
            logger.warning("qq_send_file failed for %s: %s", resolved, exc)
            return ToolResult(
                output={"error": f"QQ 文件发送失败：{type(exc).__name__}: {exc}", "file_path": str(resolved)},
                is_error=True,
            )
        self._turn_explicit_image_sent = True
        out: dict[str, Any] = {
            "sent": True,
            "openid": openid or "",
            "file_path": str(resolved),
            "filename": display_name,
            "size": format_file_size(size),
        }
        if group_openid:
            out["group_openid"] = group_openid
        return ToolResult(output=out)

    async def _tool_qq_send_image(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        image_path = str(args.get("image_path") or "").strip()
        caption = str(args.get("caption") or "").strip()
        openid, group_openid = self._resolve_active_target()
        if not openid and not group_openid:
            return ToolResult(output={"error": "当前没有关联的 QQ 会话，无法发送图片。"}, is_error=True)
        path = Path(image_path)
        if not path.is_file():
            return ToolResult(output={"error": f"图片文件不存在: {image_path}"}, is_error=True)
        try:
            await self._send_image_file(openid or "", path, caption=caption, group_openid=group_openid)
        except GroupPassiveReplyExpiredError as exc:
            logger.warning("qq_send_image skipped (group passive reply expired) for %s: %s", path, exc)
            return ToolResult(output={"error": str(exc), "image_path": str(path.resolve())}, is_error=True)
        self._turn_explicit_image_sent = True
        out: dict[str, Any] = {"sent": True, "openid": openid or "", "image_path": str(path.resolve())}
        if group_openid:
            out["group_openid"] = group_openid
        return ToolResult(output=out)

    async def _tool_shared_list(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        subdir = str(args.get("subdir") or "").strip()
        try:
            res = shared_list(self.config.runtime.shared_dir, subdir=subdir)
        except SharedFSError as exc:
            return ToolResult(output={"error": str(exc)}, is_error=True)
        return ToolResult(output=res)

    async def _tool_shared_read(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        rel_path = str(args.get("path") or "").strip()
        max_bytes = int(args.get("max_bytes") or 131_072)
        try:
            res = shared_read(self.config.runtime.shared_dir, rel_path, max_bytes=max_bytes)
        except SharedFSError as exc:
            return ToolResult(output={"error": str(exc)}, is_error=True)
        return ToolResult(output=res)

    async def _tool_shared_write(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        rel_path = str(args.get("path") or "").strip()
        content = str(args.get("content") if args.get("content") is not None else "")
        overwrite = bool(args.get("overwrite", True))
        append = bool(args.get("append", False))
        try:
            res = shared_write(
                self.config.runtime.shared_dir,
                rel_path,
                content,
                overwrite=overwrite,
                append=append,
            )
        except SharedFSError as exc:
            return ToolResult(output={"error": str(exc)}, is_error=True)
        return ToolResult(output=res)

    async def _tool_shared_delete(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        rel_path = str(args.get("path") or "").strip()
        try:
            res = shared_delete(self.config.runtime.shared_dir, rel_path)
        except SharedFSError as exc:
            return ToolResult(output={"error": str(exc)}, is_error=True)
        return ToolResult(output=res)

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
            openid, group_openid = self._resolve_active_target()
            if openid or group_openid:
                try:
                    await self._send_text(openid or "", text, group_openid=group_openid)
                except Exception as exc:
                    logger.warning("Failed to forward progress notify to QQ: %s", exc)

    async def _on_mcp_user_images(self, images: list[ImageAttachment]) -> None:
        if images:
            self._turn_user_images.extend(images)

    async def start(self) -> None:
        # 1. Clean up any orphaned ACP/MCP subprocesses from a previous run before touching plugin files or MCP port
        state_dir = self.config.runtime.effective_state_dir()
        data_dir = Path(self.config.runtime.data_dir)
        pid_dirs: list[Path] = [state_dir]
        for extra_dir in (data_dir, Path(self.config.acp_bridge.sessions_file).parent):
            try:
                if all(extra_dir.resolve() != d.resolve() for d in pid_dirs):
                    pid_dirs.append(extra_dir)
            except OSError:
                pass
        cleaned: list[int] = []
        for pdir in pid_dirs:
            cleaned.extend(cleanup_stale_managed_pids(pdir))
        if cleaned:
            logger.info("Cleaned stale managed child PIDs on startup: %s", cleaned)

        notice = pop_restart_notice(state_dir)
        if notice is None and state_dir.resolve() != data_dir.resolve():
            notice = pop_restart_notice(data_dir)
        if notice and notice.trigger == "update":
            if not self.config.acp_bridge.agy_plugin_sync:
                logger.info("Post-update AGY plugin sync skipped (agy_plugin_sync=false).")
            else:
                try:
                    if self._plugin_sync_override is not None:
                        self._plugin_sync_override()
                    elif self.acp.requires_plugin_sync and not self.registry.has_mock_plugin():
                        install_agy_plugin(config=self.config, config_path=self._config_path, mode="http")
                except Exception as exc:
                    logger.warning("Post-update plugin sync skipped: %s", exc)

        await self.registry.startup_all()
        if self.config.acp_bridge.mcp_enabled:
            await self.mcp_server.start()
            mcp_desc = f"http://{self.config.acp_bridge.mcp_host}:{self.mcp_server.bound_port}{self.config.acp_bridge.mcp_path}"
            self.acp.set_mcp_endpoint(mcp_desc, self.config.acp_bridge.mcp_token)
        else:
            self.acp.set_mcp_endpoint("", "")
            mcp_desc = "disabled"
        self.channel.start_background()
        if self.config.room.enabled:
            client = self._ensure_room_client()
            if client is not None:
                room_ids = self._bound_room_ids()
                my_mid = self._room_member_id()
                for rid in room_ids:
                    def _on_lead(new_lead: str | None, r: str = rid) -> None:
                        if new_lead:
                            self._cached_room_lead_ids[r] = new_lead

                    task = asyncio.create_task(
                        client.run_poll_loop(
                            rid,
                            member_id=my_mid,
                            register_payload_factory=lambda r=rid: self._register_payload_for_room(r),
                            on_job=self._handle_room_job,
                            stop_event=self._shutdown_event,
                            on_lead_update=_on_lead,
                        ),
                        name=f"room:poll:{rid}",
                    )
                    self._room_poll_tasks.append(task)
                logger.info("RoomHub polling enabled for rooms=%s as member=%s", room_ids, my_mid)
        g_client = self._ensure_game_client()
        if g_client is not None:
            try:
                meta = await asyncio.wait_for(g_client.meta(), timeout=2.5)
                self._apply_game_hub_meta(meta)
            except Exception as exc:
                logger.info("Initial GameHub /v1/meta sync deferred (will retry in poll loop): %s", exc)
            caller_id = self._game_hub_caller_id()
            self._game_poll_task = asyncio.create_task(
                g_client.run_event_poll_loop(
                    caller_id,
                    on_event=self._on_game_hub_event,
                    stop_event=self._shutdown_event,
                    on_meta_update=self._apply_game_hub_meta,
                ),
                name=f"gamehub:poll:{caller_id}",
            )
            logger.info("GameHub polling enabled (%s) as caller=%s", g_client.base_url, caller_id)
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
        if notice is not None and (notice.openid or notice.group_openid):
            asyncio.create_task(
                self._deliver_restart_notice(notice, prewarm_tasks),
                name="acp-qq:restart_notice",
            )
        if self.config.runtime.cleanup_enabled:
            self._temp_cleanup_task = asyncio.create_task(
                self._run_temp_cleanup_loop(),
                name="runtime:temp_cleanup",
            )
        logger.info(
            "AcpQQBridgeService started (backend=%s, MCP=%s, reverse_wakeup=%s, prewarm=%s, idle_timeout=%ds).",
            self.acp.backend,
            mcp_desc,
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
            for pn in notice.peer_notes:
                lines.append(f"• {pn}")
            await self._send_text(notice.openid, "\n".join(lines), group_openid=notice.group_openid)
        except Exception as exc:
            target = f"group:{notice.group_openid}" if notice.group_openid else notice.openid
            logger.warning("Failed to deliver post-restart notice to %s: %s", target, exc)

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

    async def _run_temp_cleanup_loop(self, interval_seconds: float = 6 * 3600.0) -> None:
        while not self._shutdown_event.is_set():
            try:
                await asyncio.to_thread(run_runtime_temp_cleanup, self.config)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.debug("Periodic temp cleanup error: %s", exc)
            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=max(60.0, float(interval_seconds)))
                return
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                return

    async def stop(self) -> None:
        logger.info("Shutting down AcpQQBridgeService...")
        self._shutdown_event.set()
        self.cancel_pending_auto_compact()
        if self._temp_cleanup_task is not None and not self._temp_cleanup_task.done():
            self._temp_cleanup_task.cancel()
            try:
                await self._temp_cleanup_task
            except (asyncio.CancelledError, Exception):
                pass
        self._temp_cleanup_task = None
        for task in list(self._room_poll_tasks):
            if not task.done():
                task.cancel()
        if self._room_poll_tasks:
            await asyncio.gather(*self._room_poll_tasks, return_exceptions=True)
            self._room_poll_tasks.clear()
        if self.room_client is not None:
            try:
                await self.room_client.close()
            except Exception as exc:
                logger.debug("Error closing room_client: %s", exc)
        if self._game_poll_task is not None and not self._game_poll_task.done():
            self._game_poll_task.cancel()
            try:
                await self._game_poll_task
            except (asyncio.CancelledError, Exception):
                pass
        self._game_poll_task = None
        if self.game_client is not None:
            try:
                await self.game_client.close()
            except Exception as exc:
                logger.debug("Error closing game_client: %s", exc)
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

    def _schedule_auto_compact(
        self,
        openid: str,
        expected_token: int,
        *,
        reply_openid: str | None = None,
        group_openid: str | None = None,
    ) -> None:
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
            self._delayed_auto_compact(
                openid,
                expected_token,
                expected_backend,
                expected_cid,
                reply_openid=reply_openid or openid,
                group_openid=group_openid,
            ),
            name=f"acp:autocompact:{openid[:8]}",
        )
        self._auto_compact_tasks[openid] = task

    @staticmethod
    def _auto_compact_error_affects_conversation(
        error_text: str,
        usage: tuple[int, int] | None,
    ) -> bool:
        """Return True when an auto-compact failure is likely to disrupt ongoing conversation."""
        low = (error_text or "").strip().lower()
        fatal_markers = (
            "context_length",
            "context window",
            "maximum context",
            "prompt is too long",
            "too many tokens",
            "token limit",
            "context_limit",
            "auth_required",
            "verification_required",
            "unauthorized",
            "invalid_api_key",
            "session not found",
            "thread not found",
            "corrupt",
        )
        if any(marker in low for marker in fatal_markers):
            return True
        if isinstance(usage, tuple) and len(usage) >= 2 and usage[1] > 0:
            if (usage[0] / usage[1]) >= 0.85:
                return True
        return False

    async def _delayed_auto_compact(
        self,
        openid: str,
        expected_token: int,
        expected_backend: str,
        expected_cid: str,
        *,
        reply_openid: str | None = None,
        group_openid: str | None = None,
    ) -> None:
        me = asyncio.current_task()
        usage_before: tuple[int, int] | None = None
        try:
            delay = max(0.0, float(self.config.acp_bridge.auto_compact_idle_delay_seconds))
            if delay > 0:
                await asyncio.sleep(delay)

            if self._shutdown_event.is_set() or self._restart_in_progress:
                return
            if not self.is_auto_compact_enabled(openid):
                return
            if self._session_turn_tokens.get(openid, self._active_turn_token) != expected_token:
                return
            if self.acp.effective_backend(openid) != expected_backend:
                return
            if (self.acp.get_conversation_id(openid) or "") != expected_cid:
                return
            if self.acp.is_busy(openid) or self.task_manager.active_task() is not None:
                return
            should, usage_before = self._should_auto_compact(openid)
            if not should:
                return

            lock = self._lock_for(openid)
            async with lock:
                if self._shutdown_event.is_set() or self._restart_in_progress:
                    return
                if not self.is_auto_compact_enabled(openid):
                    return
                if self._session_turn_tokens.get(openid, self._active_turn_token) != expected_token:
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
                    err_msg = str(res.get("error") or "未知错误").strip()
                    short_err = err_msg[:180]
                    self._auto_compact_last_summary[openid] = f"⚠️ 上下文自动压缩失败：{short_err}"
                    logger.warning("Warm-cache auto-compact failed for %s: %s", openid, err_msg)
                    cur_usage = res.get("before") if isinstance(res.get("before"), tuple) else usage_before
                    if self._auto_compact_error_affects_conversation(err_msg, cur_usage):
                        alert = (
                            f"⚠️ 上下文自动压缩失败，可能影响当前对话（{short_err}），"
                            "可手动发送 /compact 或 /new。"
                        )
                        try:
                            await self._send_text(reply_openid or openid, alert, group_openid=group_openid)
                        except Exception as exc:
                            logger.warning("Failed to send auto-compact failure alert to %s: %s", openid, exc)
                return

            notice = _format_auto_compact_notice(res)
            self._auto_compact_last_summary[openid] = notice
            logger.info("Warm-cache auto-compact succeeded for %s: %s", openid, notice)
            if self.config.acp_bridge.auto_compact_notify:
                try:
                    await self._send_text(reply_openid or openid, notice, group_openid=group_openid)
                except Exception as exc:
                    logger.warning("Failed to send auto-compact notice to %s: %s", openid, exc)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            short_err = err_msg[:180]
            self._auto_compact_last_summary[openid] = f"⚠️ 上下文自动压缩失败：{short_err}"
            logger.warning("Warm-cache auto-compact task error for %s: %s", openid, err_msg)
            cur_usage = self.acp.get_context_usage(openid) or usage_before
            if self._auto_compact_error_affects_conversation(err_msg, cur_usage):
                alert = (
                    f"⚠️ 上下文自动压缩失败，可能影响当前对话（{short_err}），"
                    "可手动发送 /compact 或 /new。"
                )
                try:
                    await self._send_text(reply_openid or openid, alert, group_openid=group_openid)
                except Exception as send_exc:
                    logger.warning("Failed to send auto-compact failure alert to %s: %s", openid, send_exc)
        finally:
            if me is not None and self._auto_compact_tasks.get(openid) is me:
                self._auto_compact_tasks.pop(openid, None)

    async def handle_inbound_message(self, msg: OfficialQQMessage) -> None:
        """Dispatch an inbound message from an external `MessageChannel` implementation."""
        await self._handle_qq_message(msg)

    def _sanitize_sender_label(self, raw: str) -> str:
        cleaned = " ".join(ch for ch in (raw or "").replace("\r", " ").replace("\n", " ").split())
        cleaned = cleaned.replace("[", "").replace("]", "").strip()
        if len(cleaned) > 64:
            cleaned = cleaned[:64].rstrip()
        return cleaned

    def _resolve_direct_sender_name(self, msg: OfficialQQMessage) -> str:
        configured = (self.config.qq_official.user_names or {}).get(msg.user_openid, "")
        if configured and configured.strip():
            return self._sanitize_sender_label(configured)
        if msg.sender_name and msg.sender_name.strip():
            return self._sanitize_sender_label(msg.sender_name)
        return ""

    def _format_direct_sender_context(self, msg: OfficialQQMessage, *, is_group: bool) -> str:
        chat_label = "QQ群聊" if is_group else "QQ私聊"
        ts_str = datetime.now().strftime("%m-%d %H:%M")
        sender_name = self._resolve_direct_sender_name(msg)
        parts = [chat_label, ts_str]
        if sender_name:
            parts.append(sender_name)
        return f"[{' '.join(parts)}]"

    async def _handle_qq_message(self, msg: OfficialQQMessage) -> None:
        group_openid = msg.group_openid if (msg.chat_type == "group" and msg.group_openid) else None
        session_key = self._resolve_session_key(msg)
        self._last_active_openid = msg.user_openid
        self._last_active_group_openid = group_openid
        if group_openid:
            logger.info(
                "QQ GROUP group=%s member=%s (mention_me=%s): %s (attachments=%d)",
                group_openid,
                msg.user_openid,
                msg.is_mention_me,
                msg.text[:100],
                len(msg.attachment_paths),
            )
        else:
            logger.info("QQ C2C from %s: %s (attachments=%d)", msg.user_openid, msg.text[:100], len(msg.attachment_paths))

        room_id = self._room_id_for_group(group_openid)
        if room_id is not None:
            stripped = msg.text.strip()
            if stripped.startswith("/"):
                head = stripped.split(None, 1)[0].lower()
                is_shared = head in ("/room", "/stop", "/continue", "/继续")
                if not msg.is_mention_me:
                    if not is_shared:
                        # Per-bot slash command targeting another bot in a shared room; never ingest as chat.
                        return
                    if not self._is_room_lead_candidate(room_id):
                        if head == "/stop":
                            self.cancel_pending_auto_compact(session_key)
                            self._cancel_local_active_room_job(room_id)
                            await self.acp.abort(session_key)
                        elif head == "/room" and self._is_admin_for_message(msg):
                            toks = stripped.split()
                            if len(toks) >= 2 and toks[1].lower() in ("elect", "election", "vote", "选举") and msg.msg_id:
                                client = self._ensure_room_client()
                                if client is not None:
                                    try:
                                        await client.control(
                                            room_id,
                                            "deposit_ticket",
                                            member_id=self._room_member_id(),
                                            extra={
                                                "msg_id": msg.msg_id,
                                                "group_openid": group_openid or "",
                                                "sender_openid": msg.user_openid,
                                                "event_id": msg.event_id,
                                                "uses_left": 5,
                                            },
                                        )
                                    except Exception:
                                        pass
                        return
                quick = await self._handle_quick_command(msg, session_key=session_key)
                if quick is not None:
                    try:
                        await self._send_text(msg.user_openid, quick, reply_msg_id=msg.msg_id, group_openid=group_openid)
                    except GroupPassiveReplyExpiredError as exc:
                        logger.warning("Quick command reply skipped (group passive reply expired) for %s: %s", session_key, exc)
                    if self._pending_restart_trigger:
                        self._pending_restart_trigger = False
                        asyncio.create_task(self._finalize_restart(), name="agy-qq:trigger_restart")
                    return
                if not msg.is_mention_me:
                    return
                # Only `/compact` (explicitly @-mentioned) forwards into the CLI session;
                # all other unhandled slash commands stay outside CLI history.
                if head != "/compact":
                    return
            elif msg.is_mention_me:
                quick = await self._handle_quick_command(msg, session_key=session_key)
                if quick is not None:
                    try:
                        await self._send_text(msg.user_openid, quick, reply_msg_id=msg.msg_id, group_openid=group_openid)
                    except GroupPassiveReplyExpiredError as exc:
                        logger.warning("Quick command reply skipped (group passive reply expired) for %s: %s", session_key, exc)
                    if self._pending_restart_trigger:
                        self._pending_restart_trigger = False
                        asyncio.create_task(self._finalize_restart(), name="agy-qq:trigger_restart")
                    return
            else:
                # If the user @-mentioned a *different* bot with a Chinese quick-command alias (e.g. `@Gemini 状态`),
                # do not ingest the command text into RoomHub / CLI sessions.
                has_other_mention = bool(msg.mentions) or ("<@!" in (msg.raw_text or "")) or ("<@" in (msg.raw_text or ""))
                if has_other_mention and is_quick_command_text(stripped, include_aliases=True):
                    return
                await self._ingest_room_message(room_id, msg)
                return

            if not stripped.startswith("/"):
                await self._ingest_room_message(room_id, msg)
                return

        quick = await self._handle_quick_command(msg, session_key=session_key)
        if quick is not None:
            try:
                await self._send_text(msg.user_openid, quick, reply_msg_id=msg.msg_id, group_openid=group_openid)
            except GroupPassiveReplyExpiredError as exc:
                logger.warning("Quick command reply skipped (group passive reply expired) for %s: %s", session_key, exc)
            if self._pending_restart_trigger:
                self._pending_restart_trigger = False
                asyncio.create_task(self._finalize_restart(), name="agy-qq:trigger_restart")
            return

        # Every fresh user message resets the auto-callback circuit breaker & cancels pending auto-compact
        self._auto_callback_counts[session_key] = 0
        self.cancel_pending_auto_compact(session_key)

        # If the user sent only rejected attachments (no text and no valid attachments),
        # reply directly with the reason instead of silently dropping or wasting an AI turn.
        if not msg.text and not msg.attachments and not msg.attachment_paths and msg.skipped_attachments:
            lines = ["⚠️ 收到你发送的附件，但未能接收："]
            for item in msg.skipped_attachments:
                lines.append(f"• {item}")
            try:
                await self._send_text(msg.user_openid, "\n".join(lines), reply_msg_id=msg.msg_id, group_openid=group_openid)
            except GroupPassiveReplyExpiredError as exc:
                logger.warning("Rejected-attachment notice skipped (group passive reply expired): %s", exc)
            return

        attachment_notes = format_inbound_attachment_notes(msg)
        if not msg.text and not attachment_notes:
            return
        is_slash_passthrough = msg.text.strip().startswith("/")
        if is_slash_passthrough:
            prompt_parts = [msg.text, *attachment_notes]
        else:
            prefix = self._format_direct_sender_context(msg, is_group=bool(group_openid))
            if msg.text:
                prompt_parts = [f"{prefix} {msg.text}", *attachment_notes]
            else:
                prompt_parts = [prefix, *attachment_notes]
        prompt = "\n".join(prompt_parts).strip()
        if not prompt:
            return

        await self._run_agy_turn_and_reply(
            user_openid=msg.user_openid,
            prompt=prompt,
            reply_msg_id=msg.msg_id,
            reply_event_id=msg.event_id,
            is_callback=False,
            group_openid=group_openid,
            session_key=session_key,
        )

    async def _ingest_room_message(self, room_id: str, msg: OfficialQQMessage) -> None:
        client = self._ensure_room_client()
        if client is None:
            return
        if not msg.text and not msg.attachments and not msg.attachment_paths:
            return
        if msg.attachments:
            att_meta = [
                {
                    "filename": a.filename,
                    "size_bytes": a.size_bytes,
                    "kind": a.kind,
                    "content_type": a.content_type,
                }
                for a in msg.attachments
            ]
        else:
            att_meta = [
                {"filename": str(a.get("filename") or ""), "size": a.get("size") or 0}
                for a in msg.raw_attachments
                if isinstance(a, dict)
            ]
        payload = {
            "member_id": self._room_member_id(),
            "text": msg.text,
            "raw_text": msg.raw_text or msg.text,
            "msg_id": msg.msg_id,
            "msg_idx": msg.msg_idx,
            "ref_msg_id": msg.ref_msg_id,
            "ref_msg_idx": msg.ref_msg_idx,
            "ref_content": msg.ref_content,
            "ref_author": msg.ref_author,
            "event_id": msg.event_id,
            "group_openid": msg.group_openid or "",
            "sender_openid": msg.user_openid,
            "sender_name": self._resolve_direct_sender_name(msg) or "群成员",
            "is_mention_me": bool(msg.is_mention_me),
            "mentions": list(msg.mentions or []),
            "attachments": att_meta,
            "attachment_notes": format_inbound_attachment_notes(msg),
        }
        try:
            res = await client.ingest(room_id, payload)
            logger.debug(
                "Ingested group message into room=%s (merged=%s, turn_id=%s, seq=%s)",
                room_id,
                res.get("merged"),
                res.get("turn_id"),
                res.get("seq"),
            )
        except Exception as exc:
            logger.warning("Failed to ingest message into RoomHub room=%s: %s", room_id, exc)

    def _format_room_job_prompt(self, job: DispatchJob) -> str:
        sections: list[str] = []
        if job.context_text.strip():
            sections.append(f"[群聊近期动态]\n{job.context_text.strip()}")
        if job.prompt.strip():
            sections.append(job.prompt.strip())
        elif job.user_text.strip():
            sections.append(f"[{job.sender_name or '群成员'}] {job.user_text.strip()}")
        return "\n\n".join(sections).strip()

    def _cancel_local_active_room_job(self, room_id: str | None) -> bool:
        if not room_id:
            return False
        act = self._active_room_jobs.get(room_id)
        if act is None or act.cancelled:
            return False
        act.cancelled = True
        act.pending_supplements.clear()
        act.supplement_event.set()
        return True

    async def _handle_room_job(self, job: DispatchJob) -> None:
        client = self._ensure_room_client()
        if client is None:
            return
        my_mid = self._room_member_id()
        session_key = f"room:{job.room_id}"
        target_group = (job.group_openid or "").strip() or self._group_openid_for_room(job.room_id) or None

        if job.is_lead:
            self._cached_room_lead_ids[job.room_id] = my_mid

        # Explicit stop/abort control signal for an actively running room job (Issue #15).
        if job.kind == "abort":
            target_tid = str(job.meta.get("target_turn_id") or job.turn_id or "").strip()
            act = self._active_room_jobs.get(job.room_id)
            if act is not None and (not target_tid or act.turn_id == target_tid):
                act.cancelled = True
                act.pending_supplements.clear()
                act.supplement_event.set()
                try:
                    await self.acp.abort(session_key)
                except Exception as exc:
                    logger.debug("Room abort ACP failed room=%s turn=%s: %s", job.room_id, target_tid, exc)
            return

        # Live supplement arriving while a room job is already executing (Issue #15).
        if job.kind == "supplement":
            target_jid = str(job.meta.get("target_job_id") or "").strip()
            supp_seq = int(job.meta.get("supplement_seq") or 0)
            supp_text = (job.prompt or job.user_text or "").strip()
            act = self._active_room_jobs.get(job.room_id)
            if act is not None and not act.cancelled and supp_text and (not target_jid or act.job_id == target_jid):
                act.pending_supplements.append((supp_seq, supp_text))
                act.supplement_event.set()
            return

        # Direct relay delivery job (Stage B3 relay_mode="relay") skips ACP execution entirely.
        if job.kind == "relay":
            relay_text = (job.relay_text or "").strip()
            relay_ok = True
            can_send_relay = bool(job.reply_msg_id) or bool(self.config.qq_official.group_allow_active_fallback)
            if relay_text and target_group and can_send_relay:
                try:
                    await self._send_markdown(
                        job.sender_openid,
                        relay_text,
                        reply_msg_id=job.reply_msg_id or None,
                        group_openid=target_group,
                    )
                except GroupPassiveReplyExpiredError as exc:
                    relay_ok = False
                    logger.warning("Room relay send skipped (ticket expired) room=%s job=%s: %s", job.room_id, job.job_id, exc)
                except Exception as exc:
                    relay_ok = False
                    logger.warning("Room relay send failed room=%s job=%s: %s", job.room_id, job.job_id, exc)
            try:
                await client.reply(
                    job.room_id,
                    {"member_id": my_mid, "job_id": job.job_id, "turn_id": job.turn_id, "ok": relay_ok, "text": ""},
                )
            except Exception as exc:
                logger.warning("Room relay ack failed room=%s job=%s: %s", job.room_id, job.job_id, exc)
            return

        full_prompt = self._format_room_job_prompt(job)
        if not full_prompt:
            return

        is_silent_election = job.kind in ("election_speech", "election_vote", "election_inauguration") and bool(
            job.meta.get("silent_turn", True)
        )
        if is_silent_election:
            target_group = None

        self._auto_callback_counts[session_key] = 0
        self.cancel_pending_auto_compact(session_key)

        supports_steer = bool(self.acp.supports_steering_for(session_key)) and not is_silent_election
        initial_supp_seq = int(job.meta.get("supplement_seq") or 0)
        act_state = _ActiveRoomJobState(
            room_id=job.room_id,
            turn_id=job.turn_id,
            job_id=job.job_id,
            session_key=session_key,
            supports_steering=supports_steer,
            seen_supplement_seq=initial_supp_seq,
        )

        def _format_supplement_prompt(items: list[str], *, live_steer: bool) -> str:
            joined = "\n".join(x for x in items if x).strip()
            if live_steer:
                return (
                    "[任务执行期间收到用户实时补充要求，请结合你当前已查到的进度与上下文直接调整并给出合并后的完整答复；"
                    "已完成且仍有效的查询或有副作用的操作请勿重复执行]\n"
                    f"{joined}"
                )
            return (
                "[任务执行期间收到用户补充要求，请结合你刚才已查询/完成的上下文结果一并整合，直接给出完整最终答复；"
                "已完成且仍有效的查询或有副作用的操作请勿重复执行]\n"
                f"{joined}"
            )

        lock = self._lock_for(session_key)
        queued_images: list[ImageAttachment] = []
        resp: dict[str, Any] | None = None
        reply_text = ""
        ok = False
        err_text = ""

        async with lock:
            self._active_turn_token += 1
            my_token = self._active_turn_token
            self._session_turn_tokens[session_key] = my_token
            self._active_turn_openid = None if is_silent_election else (job.sender_openid or "")
            self._active_turn_group_openid = target_group
            self._turn_user_images = []
            self._turn_explicit_image_sent = False
            self._active_room_jobs[job.room_id] = act_state
            if not is_silent_election:
                await self._sync_game_hub_context(
                    session_key=session_key,
                    openid=job.sender_openid or "",
                    group_openid=target_group or "",
                    room_id=job.room_id,
                )
            superseded_tasks: list[asyncio.Task[Any]] = []
            try:
                if supports_steer:
                    ask_task: asyncio.Task[Any] = asyncio.create_task(
                        self.acp.ask(session_key, full_prompt, allow_steer=True),
                        name=f"room:ask:{job.room_id}:{job.job_id[:8]}",
                    )
                    while True:
                        if act_state.cancelled:
                            break
                        if act_state.pending_supplements:
                            drained = list(act_state.pending_supplements)
                            act_state.pending_supplements.clear()
                            act_state.supplement_event.clear()
                            act_state.seen_supplement_seq = max(
                                act_state.seen_supplement_seq,
                                *(s for s, _ in drained),
                            )
                            steer_prompt = _format_supplement_prompt([t for _, t in drained], live_steer=True)
                            superseded_tasks.append(ask_task)
                            ask_task = asyncio.create_task(
                                self.acp.ask(session_key, steer_prompt, allow_steer=True),
                                name=f"room:steer:{job.room_id}:{job.job_id[:8]}",
                            )
                            continue
                        wait_ev = asyncio.create_task(act_state.supplement_event.wait())
                        try:
                            done, _ = await asyncio.wait({ask_task, wait_ev}, return_when=asyncio.FIRST_COMPLETED)
                        finally:
                            if not wait_ev.done():
                                wait_ev.cancel()
                                try:
                                    await wait_ev
                                except (asyncio.CancelledError, Exception):
                                    pass
                        if ask_task in done:
                            if act_state.pending_supplements and not act_state.cancelled:
                                # Consume supplements that arrived right as ask_task completed
                                drained = list(act_state.pending_supplements)
                                act_state.pending_supplements.clear()
                                act_state.supplement_event.clear()
                                act_state.seen_supplement_seq = max(
                                    act_state.seen_supplement_seq,
                                    *(s for s, _ in drained),
                                )
                                merge_prompt = _format_supplement_prompt([t for _, t in drained], live_steer=False)
                                superseded_tasks.append(ask_task)
                                ask_task = asyncio.create_task(
                                    self.acp.ask(session_key, merge_prompt, allow_steer=True),
                                    name=f"room:merge:{job.room_id}:{job.job_id[:8]}",
                                )
                                continue
                            break
                    if act_state.cancelled:
                        if not ask_task.done():
                            superseded_tasks.append(ask_task)
                        ok = False
                        reply_text = ""
                        err_text = "aborted"
                    else:
                        result = await ask_task
                        ok = bool(result.ok) and not result.cancelled and not result.superseded
                        reply_text = (result.response or "").strip()
                        err_text = result.error or ("" if ok else f"status={result.status}")
                else:
                    result = await self.acp.ask(session_key, full_prompt, allow_steer=False)
                    ok = bool(result.ok) and not result.cancelled and not result.superseded
                    reply_text = (result.response or "").strip()
                    err_text = result.error or ("" if ok else f"status={result.status}")
                    # Non-steering engine (e.g. DSH): drain accumulated supplements in order before replying.
                    merge_rounds = 0
                    while ok and act_state.pending_supplements and not act_state.cancelled and merge_rounds < 4:
                        merge_rounds += 1
                        drained = list(act_state.pending_supplements)
                        act_state.pending_supplements.clear()
                        act_state.supplement_event.clear()
                        act_state.seen_supplement_seq = max(
                            act_state.seen_supplement_seq,
                            *(s for s, _ in drained),
                        )
                        merge_prompt = _format_supplement_prompt([t for _, t in drained], live_steer=False)
                        result = await self.acp.ask(session_key, merge_prompt, allow_steer=False)
                        ok = bool(result.ok) and not result.cancelled and not result.superseded
                        reply_text = (result.response or "").strip()
                        err_text = result.error or ("" if ok else f"status={result.status}")

                # Submit reply with race check for late-arriving supplements before final delivery.
                for _attempt in range(4):
                    if act_state.cancelled:
                        return
                    try:
                        resp = await client.reply(
                            job.room_id,
                            {
                                "member_id": my_mid,
                                "job_id": job.job_id,
                                "turn_id": job.turn_id,
                                "ok": ok,
                                "text": reply_text,
                                "error": err_text,
                                "seen_supplement_seq": act_state.seen_supplement_seq,
                            },
                        )
                    except Exception as exc:
                        logger.warning("Failed to submit room reply for job=%s room=%s: %s", job.job_id, job.room_id, exc)
                        return
                    if resp.get("needs_followup_merge") and not act_state.cancelled:
                        missed = [str(x) for x in (resp.get("pending_supplements") or []) if str(x).strip()]
                        act_state.seen_supplement_seq = max(
                            act_state.seen_supplement_seq,
                            int(resp.get("latest_supplement_seq") or 0),
                        )
                        act_state.pending_supplements.clear()
                        act_state.supplement_event.clear()
                        if missed:
                            merge_prompt = _format_supplement_prompt(missed, live_steer=False)
                            result = await self.acp.ask(session_key, merge_prompt, allow_steer=False)
                            ok = bool(result.ok) and not result.cancelled and not result.superseded
                            reply_text = (result.response or "").strip()
                            err_text = result.error or ("" if ok else f"status={result.status}")
                            continue
                    break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Room job %s failed in room=%s", job.job_id, job.room_id)
                ok = False
                reply_text = ""
                err_text = f"{type(exc).__name__}: {exc}"
                if not act_state.cancelled and resp is None:
                    try:
                        resp = await client.reply(
                            job.room_id,
                            {
                                "member_id": my_mid,
                                "job_id": job.job_id,
                                "turn_id": job.turn_id,
                                "ok": False,
                                "text": "",
                                "error": err_text,
                                "seen_supplement_seq": act_state.seen_supplement_seq,
                            },
                        )
                    except Exception:
                        pass
            finally:
                for st in superseded_tasks:
                    if not st.done():
                        st.cancel()
                    try:
                        await st
                    except (asyncio.CancelledError, Exception):
                        pass
                if self._active_room_jobs.get(job.room_id) is act_state:
                    self._active_room_jobs.pop(job.room_id, None)
                if self._active_turn_token == my_token:
                    queued_images = list(self._turn_user_images)
                    self._turn_user_images = []
                    self._active_turn_openid = None
                    self._active_turn_group_openid = None
                else:
                    queued_images = []

        if resp is None or act_state.cancelled:
            return

        new_lead = resp.get("lead_id")
        if isinstance(new_lead, str) and new_lead:
            self._cached_room_lead_ids[job.room_id] = new_lead

        send_text = str(resp.get("send_text") if resp.get("send_text") is not None else reply_text).strip()
        send_group = str(resp.get("group_openid") or "").strip() or target_group
        send_msg_id = str(resp.get("reply_msg_id") or "").strip() or None
        if resp.get("should_send") and send_text and send_group:
            try:
                await self._send_markdown(
                    job.sender_openid or "",
                    send_text,
                    reply_msg_id=send_msg_id,
                    group_openid=send_group,
                )
                sent_meta = getattr(self.channel, "last_sent_msg_meta", None)
                if isinstance(sent_meta, dict) and (sent_meta.get("id") or sent_meta.get("msg_idx")) and resp.get("seq"):
                    try:
                        await client.control(
                            job.room_id,
                            "record_sent_msg",
                            member_id=my_mid,
                            extra={
                                "seq": int(resp.get("seq") or 0),
                                "qq_msg_id": str(sent_meta.get("id") or ""),
                                "qq_msg_idx": str(sent_meta.get("msg_idx") or ""),
                            },
                        )
                    except Exception:
                        pass
            except GroupPassiveReplyExpiredError as exc:
                logger.warning(
                    "Room reply archived safely (group passive reply expired) room=%s job=%s seq=%s: %s",
                    job.room_id,
                    job.job_id,
                    resp.get("seq"),
                    exc,
                )
            except Exception as exc:
                logger.warning("Room reply QQ send failed room=%s job=%s: %s", job.room_id, job.job_id, exc)

        if send_group and resp.get("should_send"):
            for idx, img in enumerate(queued_images):
                try:
                    ext = "png" if "png" in img.mime_type.lower() else "jpg"
                    await self._send_image(
                        job.sender_openid or "",
                        img.data,
                        filename=f"screen_{idx + 1}.{ext}",
                        reply_msg_id=send_msg_id,
                        group_openid=send_group,
                    )
                except Exception as exc:
                    logger.warning("Failed to send queued room image #%d: %s", idx + 1, exc)

        if ok:
            self._schedule_auto_compact(
                session_key,
                my_token,
                reply_openid=job.sender_openid or "",
                group_openid=send_group,
            )

    async def _on_background_task_finished(self, record: TaskRecord, awaited_by_waiter: bool) -> None:
        meta_openid = str(record.metadata.get("qq_openid") or "").strip()
        meta_group = str(record.metadata.get("qq_group_openid") or "").strip() or None
        if meta_openid or meta_group:
            openid = meta_openid
            group_openid = meta_group
        else:
            fallback_openid, fallback_group = self._resolve_active_target()
            openid = (fallback_openid or "").strip()
            group_openid = fallback_group
        if not openid and not group_openid:
            logger.info("Background task %s finished but no QQ target is bound; skipping callback.", record.task_id)
            return
        session_key = str(record.metadata.get("qq_session_key") or "").strip() or (
            f"group:{group_openid}" if group_openid else openid
        )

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

        # 3. Wait for any in-flight AGY turn on this session to release its lock first, then re-check if task_wait observed it!
        lock = self._lock_for(session_key)
        async with lock:
            if self.task_manager.was_finished_observed_by_waiter(record.task_id):
                logger.info(
                    "Task %s was already observed by task_wait before turn ended; skipping reverse-wakeup.",
                    record.task_id,
                )
                return

            # 4. Direct-push fallback if reverse-wakeup is disabled or circuit breaker tripped
            count = self._auto_callback_counts.get(session_key, 0)
            limit = max(0, int(self.config.acp_bridge.max_auto_callbacks))
            if not self.config.acp_bridge.reverse_wakeup_enabled or count >= limit:
                reason = "已触发连续自动回调熔断保护" if count >= limit and self.config.acp_bridge.reverse_wakeup_enabled else "反向回调已关闭"
                summary_msg = (
                    f"📢 后台任务完成（{reason}，直接汇报）：\n"
                    f"{record.result_summary or record.error or record.status.value}"
                )
                try:
                    await self._send_text(openid, summary_msg, group_openid=group_openid)
                    if settlement_path and Path(settlement_path).is_file():
                        await self._send_image_file(openid, settlement_path, group_openid=group_openid)
                except Exception as exc:
                    logger.warning("Direct fallback notification failed for %s: %s", record.task_id, exc)
                return

            # 5. Reverse-wake AGY on the same conversation_id to inspect screenshot & decide next step!
            self._auto_callback_counts[session_key] = count + 1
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
            plugin_cb = self.registry.format_task_callback(record)
            if plugin_cb is not None:
                extra_lines, instructions = plugin_cb
                callback_lines.extend(extra_lines)
                if record.error:
                    callback_lines.append(f"- 异常信息: {record.error}")
            else:
                if record.error:
                    callback_lines.append(f"- 异常信息: {record.error}")
                instructions = (
                    "\n请你处理本次后台回调：\n"
                    "1. 根据任务最终状态、执行摘要与异常信息，给出简洁清晰的中文汇报；\n"
                    "2. 如果用户此前要求继续执行后续步骤或重试，可按需继续推进；\n"
                    "3. 如需把生成的文件或图片发给用户，可调用对应的通道发送工具。"
                )
            callback_lines.append(f"- 当前连续自动回调次数: {count + 1}/{limit}")
            callback_lines.append(instructions)
            callback_prompt = "\n".join(callback_lines)

            logger.info(
                "Reverse-waking AGY for session=%s on task=%s (%s), callback=%d/%d",
                session_key,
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
                group_openid=group_openid,
                session_key=session_key,
            )

    async def _run_agy_turn_and_reply(
        self,
        user_openid: str,
        prompt: str,
        reply_msg_id: str | None = None,
        reply_event_id: str = "",
        is_callback: bool = False,
        settlement_path: str = "",
        *,
        group_openid: str | None = None,
        session_key: str | None = None,
    ) -> None:
        sk = session_key or (f"group:{group_openid}" if group_openid else user_openid)
        # In ACP mode, user messages steer the live conversation immediately without waiting on a per-session lock;
        # wait politely only if a short auto-compact is currently in flight, or when steering isn't supported.
        if (
            self.acp.supports_steering_for(sk)
            and not is_callback
            and sk not in self._auto_compact_running
        ):
            await self._execute_locked_agy_turn(
                user_openid=user_openid,
                prompt=prompt,
                reply_msg_id=reply_msg_id,
                reply_event_id=reply_event_id,
                is_callback=False,
                settlement_path=settlement_path,
                allow_steer=True,
                group_openid=group_openid,
                session_key=sk,
            )
            return

        lock = self._lock_for(sk)
        async with lock:
            await self._execute_locked_agy_turn(
                user_openid=user_openid,
                prompt=prompt,
                reply_msg_id=reply_msg_id,
                reply_event_id=reply_event_id,
                is_callback=is_callback,
                settlement_path=settlement_path,
                allow_steer=False,
                group_openid=group_openid,
                session_key=sk,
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
        *,
        group_openid: str | None = None,
        session_key: str | None = None,
    ) -> None:
        sk = session_key or (f"group:{group_openid}" if group_openid else user_openid)
        self._active_turn_token += 1
        my_token = self._active_turn_token
        self._session_turn_tokens[sk] = my_token
        self._active_turn_openid = user_openid
        self._active_turn_group_openid = group_openid
        self._turn_user_images = []
        self._turn_explicit_image_sent = False
        room_for_sync = sk[5:] if sk.startswith("room:") else ""
        await self._sync_game_hub_context(
            session_key=sk,
            openid=user_openid,
            group_openid=group_openid or "",
            room_id=room_for_sync,
        )
        seen_tools: list[str] = []
        hint_task: asyncio.Task[None] | None = None

        stream = (
            self.channel.open_c2c_stream(user_openid, reply_msg_id=reply_msg_id, event_id=reply_event_id)
            if (not is_callback and not group_openid and self.channel.can_stream_c2c(user_openid, reply_msg_id))
            else None
        )

        async def _on_step(su: dict[str, Any]) -> None:
            tname = su.get("tool_name")
            if isinstance(tname, str) and tname and tname not in seen_tools:
                seen_tools.append(tname)

        async def _on_text(_delta: str, full_text: str) -> None:
            if stream is not None and self._session_turn_tokens.get(sk) == my_token:
                await stream.update(full_text)

        hint_delay = int(self.config.acp_bridge.progress_hint_seconds)
        if not is_callback and hint_delay > 0:
            async def _send_progress_hint() -> None:
                try:
                    await asyncio.sleep(hint_delay)
                    if self._session_turn_tokens.get(sk) != my_token:
                        return
                    if stream is not None and stream.has_sent_chunks:
                        return
                    if seen_tools:
                        tools_str = "、".join(seen_tools[-3:])
                        txt = f"（处理中：{tools_str}…）"
                    else:
                        txt = "（还在看，马上回来…）"
                    await self._send_text(user_openid, txt, reply_msg_id=reply_msg_id, group_openid=group_openid)
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.debug("Progress hint send skipped: %s", exc)

            hint_task = asyncio.create_task(_send_progress_hint(), name=f"qq:hint:{sk[:8]}")

        try:
            result = await self.acp.ask(
                sk,
                prompt,
                allow_steer=allow_steer,
                on_step=_on_step,
                on_text=_on_text if stream is not None else None,
            )
        except asyncio.TimeoutError as exc:
            backend_lbl = self.acp.backend_display_name_for(sk)
            detail = str(exc).strip() or f"{backend_lbl} 响应超时"
            logger.warning("%s turn timed out for session=%s: %s", backend_lbl, sk, detail)
            if stream is not None:
                if stream.has_sent_chunks:
                    await stream.complete()
                else:
                    stream.cancel()
            if self._session_turn_tokens.get(sk) == my_token:
                try:
                    await self._send_text(
                        user_openid,
                        f"⏱️ {detail}（已自动中止后台轮次）。\n"
                        "💡 如上下文偏大可发 /compact 或 /new，或用 /effort medium 降低思考档位。",
                        reply_msg_id=reply_msg_id,
                        group_openid=group_openid,
                    )
                except GroupPassiveReplyExpiredError as send_exc:
                    logger.warning("Timeout notice skipped (group passive reply expired) for %s: %s", sk, send_exc)
            return
        except Exception as exc:
            backend_lbl = self.acp.backend_display_name_for(sk)
            logger.exception("%s turn execution failed for session=%s", backend_lbl, sk)
            if stream is not None:
                if stream.has_sent_chunks:
                    await stream.complete()
                else:
                    stream.cancel()
            if self._session_turn_tokens.get(sk) == my_token:
                try:
                    await self._send_text(
                        user_openid,
                        f"⚠️ 唤起 {backend_lbl} 执行失败：{type(exc).__name__}: {exc}",
                        reply_msg_id=reply_msg_id,
                        group_openid=group_openid,
                    )
                except GroupPassiveReplyExpiredError as send_exc:
                    logger.warning("Error notice skipped (group passive reply expired) for %s: %s", sk, send_exc)
            return
        finally:
            if hint_task is not None and not hint_task.done():
                hint_task.cancel()
                try:
                    await hint_task
                except (asyncio.CancelledError, Exception):
                    pass
            is_latest_turn = self._session_turn_tokens.get(sk) == my_token
            if self._active_turn_token == my_token:
                queued_images = list(self._turn_user_images)
                explicit_sent = self._turn_explicit_image_sent
                self._turn_user_images = []
                self._active_turn_openid = None
                self._active_turn_group_openid = None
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

        # Bind newly started background task (if any) to this session for future reverse-wakeup
        active = self.task_manager.active_task()
        if active is not None:
            active.metadata["qq_openid"] = user_openid
            active.metadata["qq_session_key"] = sk
            if group_openid:
                active.metadata["qq_group_openid"] = group_openid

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
                await self._send_markdown(user_openid, reply_text, reply_msg_id=reply_msg_id, group_openid=group_openid)
            except Exception as exc:
                logger.warning("Failed to send AGY reply to QQ session=%s: %s", sk, exc)

        # Push any screenshots requested via screen_capture(send_to_qq=True)
        for idx, img in enumerate(queued_images):
            try:
                ext = "png" if "png" in img.mime_type.lower() else "jpg"
                await self._send_image(
                    user_openid,
                    img.data,
                    filename=f"screen_{idx + 1}.{ext}",
                    reply_msg_id=reply_msg_id,
                    group_openid=group_openid,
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
                    await self._send_image_file(user_openid, p, reply_msg_id=reply_msg_id, group_openid=group_openid)
                except Exception as exc:
                    logger.warning("Failed to auto-send settlement screenshot %s: %s", p, exc)

        if result.ok:
            if prompt.strip().lower().startswith("/compact"):
                ckey = self._auto_compact_cooldown_key(sk)
                self._auto_compact_last_at[ckey] = time.monotonic()
            else:
                self._schedule_auto_compact(sk, my_token, reply_openid=user_openid, group_openid=group_openid)


AgyQQBridgeService = AcpQQBridgeService
