from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from autoarkknights.bot.qq_official import OfficialQQMessage, QQOfficialBotClient
from autoarkknights.bridge.agy_runner import AgyRunner
from autoarkknights.config import AppConfig
from autoarkknights.core.registry import ToolRegistry, ToolSpec
from autoarkknights.core.task_manager import TaskManager, TaskRecord, TaskStatus
from autoarkknights.core.types import ImageAttachment, SessionContext, ToolResult
from autoarkknights.games.arknights.plugin import ArknightsPlugin
from autoarkknights.mcp.server import MCPProtocolHandler, StreamableHTTPMCPServer

logger = logging.getLogger(__name__)


class AgyQQBridgeService:
    """Unified resident daemon hosting Official QQ Bot (WebSocket C2C), local Streamable HTTP MCP,
    on-demand Antigravity CLI (`agy`) sessions, and automatic reverse-wakeup on background task completion.
    """

    def __init__(
        self,
        config: AppConfig,
        agy_command_override: list[str] | None = None,
    ) -> None:
        self.config = config
        self.config.ensure_directories()

        self.registry = ToolRegistry()
        self.task_manager = TaskManager()
        self.ark_plugin: ArknightsPlugin | None = None
        if config.arknights.enabled:
            self.ark_plugin = ArknightsPlugin(config=config, task_manager=self.task_manager)
            self.registry.register_plugin(self.ark_plugin)

        self.agy = AgyRunner(config=config.agy_bridge, command_override=agy_command_override)
        self.qq = QQOfficialBotClient(config=config.qq_official, on_message=self._handle_qq_message)

        # Active turn routing state (maps MCP side effects back to the triggering QQ user)
        self._active_turn_openid: str | None = None
        self._last_active_openid: str | None = (
            config.qq_official.allowed_openids[0] if config.qq_official.allowed_openids else None
        )
        self._turn_user_images: list[ImageAttachment] = []
        self._turn_explicit_image_sent: bool = False
        self._auto_callback_counts: dict[str, int] = {}
        self._turn_locks: dict[str, asyncio.Lock] = {}

        # Register bridge-specific QQ screenshot push tool so AGY can push saved screenshots anytime
        self._register_qq_bridge_tools()

        # Wire MCP server & background task completion listener
        mcp_ctx = SessionContext(session_id="mcp:agy-qq", notify_callback=self._on_mcp_notify)
        self.mcp_handler = MCPProtocolHandler(
            registry=self.registry,
            session_context=mcp_ctx,
            on_user_images=self._on_mcp_user_images,
        )
        self.mcp_server = StreamableHTTPMCPServer(
            handler=self.mcp_handler,
            host=config.agy_bridge.mcp_host,
            port=config.agy_bridge.mcp_port,
            path=config.agy_bridge.mcp_path,
            auth_token=config.agy_bridge.mcp_token,
        )
        self.task_manager.add_completion_listener(self._on_background_task_finished)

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
                            "description": "本机图片绝对路径（例如回调给你的结算截图路径 D:\\AutoArkKnights\\data\\screenshots\\...）。",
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
        await self.registry.startup_all()
        await self.mcp_server.start()
        self.qq.start_background()
        logger.info(
            "AgyQQBridgeService started (MCP=http://%s:%d%s, reverse_wakeup=%s).",
            self.config.agy_bridge.mcp_host,
            self.mcp_server.bound_port,
            self.config.agy_bridge.mcp_path,
            self.config.agy_bridge.reverse_wakeup_enabled,
        )

    async def stop(self) -> None:
        logger.info("Shutting down AgyQQBridgeService...")
        await self.qq.close()
        await self.agy.shutdown()
        await self.task_manager.shutdown()
        await self.mcp_server.stop()
        await self.registry.shutdown_all()

    async def _handle_quick_command(self, msg: OfficialQQMessage) -> str | None:
        cmd = msg.text.strip().lower()
        if cmd in ("/help", "help", "帮助"):
            return (
                "🎮 AutoArkKnights × Antigravity (AGY) 助手\n"
                "直接发自然语言即可驱动 AGY 控制模拟器、搜 PRTS 作业并自动抄作业！\n\n"
                "快捷指令（秒回不耗模型）：\n"
                "• /status — 查看后台挂机任务与 AGY 会话状态\n"
                "• /stop — 立即中止当前后台 MAA 任务及正在运行的 AGY 轮次\n"
                "• /new — 开启全新 AGY 对话（清除上下文）\n"
                "• /help — 显示本帮助"
            )
        if cmd in ("/status", "状态"):
            active = self.task_manager.active_task()
            recent = self.task_manager.list_recent(limit=2)
            conv_id = self.agy.get_conversation_id(msg.user_openid) or "（尚未创建）"
            warm = "活跃" if self.agy.is_process_warm(msg.user_openid) else "休眠（按需唤起）"
            lines = [
                f"🧠 AGY 会话: {warm} | ID={conv_id[:12]}",
                f"🔄 自动回调计数: {self._auto_callback_counts.get(msg.user_openid, 0)}/{self.config.agy_bridge.max_auto_callbacks}",
            ]
            if active:
                lines.append(f"⚙️ 运行中任务: [{active.task_id}] {active.name} ({active.status.value})")
            else:
                lines.append("⚙️ 运行中任务: 无")
            if recent:
                last = recent[0]
                lines.append(f"🕘 最近任务: [{last['task_id']}] {last['name']} -> {last['status']}")
            return "\n".join(lines)
        if cmd in ("/stop", "停止"):
            aborted_agy = await self.agy.abort(msg.user_openid)
            stopped_task, task_msg = await self.task_manager.cancel_task()
            self._auto_callback_counts[msg.user_openid] = 0
            parts = []
            if stopped_task:
                parts.append(task_msg)
            if aborted_agy:
                parts.append("已中止当前运行中的 AGY 推理进程。")
            if not parts:
                parts.append("当前没有正在运行的后台任务或 AGY 进程。")
            return "⏹️ " + " ".join(parts)
        if cmd in ("/new", "/reset", "新对话"):
            await self.agy.reset(msg.user_openid)
            self._auto_callback_counts[msg.user_openid] = 0
            return "✨ 已重置你的 AGY 对话上下文，下一条消息将开启全新会话。"
        return None

    async def _handle_qq_message(self, msg: OfficialQQMessage) -> None:
        self._last_active_openid = msg.user_openid
        logger.info("QQ C2C from %s: %s (attachments=%d)", msg.user_openid, msg.text[:100], len(msg.attachment_paths))

        quick = await self._handle_quick_command(msg)
        if quick is not None:
            await self.qq.send_c2c_text(msg.user_openid, quick, reply_msg_id=msg.msg_id)
            return

        # Every fresh user message resets the auto-callback circuit breaker
        self._auto_callback_counts[msg.user_openid] = 0

        prompt_parts: list[str] = []
        if msg.text:
            prompt_parts.append(msg.text)
        for att_path in msg.attachment_paths:
            prompt_parts.append(f"[用户附带图片文件: {att_path}，请用 read_file 查看图片内容]")
        prompt = "\n".join(prompt_parts).strip()
        if not prompt:
            return

        await self._run_agy_turn_and_reply(
            user_openid=msg.user_openid,
            prompt=prompt,
            reply_msg_id=msg.msg_id,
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
            limit = max(0, int(self.config.agy_bridge.max_auto_callbacks))
            if not self.config.agy_bridge.reverse_wakeup_enabled or count >= limit:
                reason = "已触发连续自动回调熔断保护" if count >= limit and self.config.agy_bridge.reverse_wakeup_enabled else "反向回调已关闭"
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
            if record.error:
                callback_lines.append(f"- 异常信息: {record.error}")
            if settlement_path:
                callback_lines.append(f"- 结算截图路径: {settlement_path}")
            callback_lines.append(f"- 当前连续自动回调次数: {count + 1}/{limit}")
            callback_lines.append(
                "\n请你处理本次后台回调：\n"
                "1. 如有结算截图路径，先用 read_file 查看该截图确认是否三星通关、代理翻车或弹窗阻塞；\n"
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
        is_callback: bool = False,
        settlement_path: str = "",
    ) -> None:
        lock = self._lock_for(user_openid)
        async with lock:
            await self._execute_locked_agy_turn(
                user_openid=user_openid,
                prompt=prompt,
                reply_msg_id=reply_msg_id,
                is_callback=is_callback,
                settlement_path=settlement_path,
            )

    async def _execute_locked_agy_turn(
        self,
        user_openid: str,
        prompt: str,
        reply_msg_id: str | None = None,
        is_callback: bool = False,
        settlement_path: str = "",
    ) -> None:
        self._active_turn_openid = user_openid
        self._turn_user_images = []
        self._turn_explicit_image_sent = False
        try:
            result = await self.agy.ask(user_openid, prompt)
        except Exception as exc:
            logger.exception("AGY turn execution failed for openid=%s", user_openid)
            await self.qq.send_c2c_text(
                user_openid,
                f"⚠️ 唤起 AGY 执行失败：{type(exc).__name__}: {exc}",
                reply_msg_id=reply_msg_id,
            )
            return
        finally:
            queued_images = list(self._turn_user_images)
            explicit_sent = self._turn_explicit_image_sent
            self._turn_user_images = []
            self._active_turn_openid = None

        # Bind newly started background task (if any) to this user_openid for future reverse-wakeup
        active = self.task_manager.active_task()
        if active is not None:
            active.metadata["qq_openid"] = user_openid

        reply_text = result.response
        if not result.ok:
            err_part = result.error or f"status={result.status}"
            reply_text = f"⚠️ AGY 返回异常（{err_part}）\n{reply_text}".strip()
        if not reply_text:
            reply_text = "✅ AGY 已完成本次操作。"

        try:
            await self.qq.send_c2c_text(user_openid, reply_text, reply_msg_id=reply_msg_id)
        except Exception as exc:
            logger.warning("Failed to send AGY text reply to QQ openid=%s: %s", user_openid, exc)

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
