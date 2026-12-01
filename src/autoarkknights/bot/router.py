from __future__ import annotations

import logging
from typing import Any

from autoarkknights.config import AppConfig
from autoarkknights.core.agent import GameAgent
from autoarkknights.core.registry import ToolRegistry
from autoarkknights.core.task_manager import TaskManager
from autoarkknights.core.types import AgentReply, ImageAttachment, SessionContext
from autoarkknights.games.arknights.plugin import ArknightsPlugin

logger = logging.getLogger(__name__)

HELP_TEXT = """🤖 AutoArkKnights 助手使用指南

【快捷指令（秒回，不消耗 AI Token）】
• /help   查看本帮助
• /status 查看模拟器、MAA 占用与后台任务状态
• /shot   立即截取当前游戏实时画面发给你
• /stop   立即中止当前运行中的抄作业/日常任务
• /clear  清空当前会话的 AI 对话记忆
• /model  查看当前接入的大模型与已加载工具

【自然语言对话示例】
• “看看今天早上的 MAA 日志有没有报错”
• “查看现在的 MAA 配置，把自动肉鸽关掉，其他日常打开”
• “帮我跑一下今天的明日方舟日常”
• “帮我搜一下 OS-10 稳一点的 PRTS 作业，切到关卡后帮我打完”
• “截个图看看现在在哪个界面，帮我点一下开始行动”"""


class MessageRouter:
    """Routes incoming messages (from QQ OneBot or local CLI) to instant commands or the AI GameAgent."""

    def __init__(
        self,
        config: AppConfig,
        agent: GameAgent,
        registry: ToolRegistry,
        task_manager: TaskManager,
        arknights_plugin: ArknightsPlugin | None = None,
    ) -> None:
        self.config = config
        self.agent = agent
        self.registry = registry
        self.tasks = task_manager
        self.arknights = arknights_plugin

    def _parse_command(self, text: str) -> tuple[str, str] | None:
        stripped = text.strip()
        if not stripped:
            return None
        for prefix in self.config.onebot.command_prefixes:
            if stripped.startswith(prefix):
                body = stripped[len(prefix) :].strip()
                if not body:
                    return None
                parts = body.split(maxsplit=1)
                cmd = parts[0].lower()
                arg = parts[1].strip() if len(parts) > 1 else ""
                return cmd, arg
        return None

    async def process(
        self,
        text: str,
        ctx: SessionContext,
        user_images: list[ImageAttachment] | None = None,
    ) -> AgentReply:
        cmd_pair = self._parse_command(text)
        if cmd_pair is not None:
            cmd, _arg = cmd_pair
            handled = await self._handle_command(cmd, ctx)
            if handled is not None:
                return handled

        try:
            return await self.agent.handle_message(text, ctx, user_images=user_images)
        except Exception as exc:
            logger.exception("Agent failed for session %s", ctx.session_id)
            return AgentReply(text=f"❌ AI 处理请求时出错：{type(exc).__name__}: {exc}")

    async def _handle_command(self, cmd: str, ctx: SessionContext) -> AgentReply | None:
        if cmd in ("help", "h", "帮助"):
            return AgentReply(text=HELP_TEXT)

        if cmd in ("clear", "reset", "新对话"):
            self.agent.sessions.clear(ctx.session_id)
            return AgentReply(text="🧹 已清空当前会话的对话记忆。")

        if cmd in ("stop", "cancel", "停止"):
            ok, msg = await self.tasks.cancel_task()
            icon = "⏹️" if ok else "ℹ️"
            return AgentReply(text=f"{icon} {msg}")

        if cmd in ("model", "tools"):
            tools = self.registry.list_tool_names()
            plugins = [p.name for p in self.registry.plugins]
            return AgentReply(
                text=(
                    f"🧠 当前模型：{self.config.llm.model}\n"
                    f"🔗 接口地址：{self.config.llm.base_url}\n"
                    f"🎮 已启用插件：{', '.join(plugins) or '无'}\n"
                    f"🛠️ 已注册工具（{len(tools)} 个）：{', '.join(tools)}"
                )
            )

        if cmd in ("status", "状态"):
            return await self._cmd_status(ctx)

        if cmd in ("shot", "screen", "截图"):
            return await self._cmd_shot()

        return None

    async def _cmd_status(self, ctx: SessionContext) -> AgentReply:
        lines = [f"📊 AutoArkKnights 状态（模型：{self.config.llm.model}）"]
        active = self.tasks.active_task()
        if active:
            info = active.to_dict()
            lines.append(f"• 运行中任务：[{info['task_id']}] {info['name']}（已运行 {info['elapsed_seconds']}s）")
            if info["recent_progress"]:
                lines.append(f"  最新进度：{info['recent_progress'][-1]}")
        else:
            lines.append("• 运行中任务：空闲")

        if self.arknights is not None:
            res = await self.registry.execute("emulator_status", {}, ctx)
            data: dict[str, Any] = res.output if isinstance(res.output, dict) else {}
            if "error" in data:
                lines.append(f"• 模拟器检查异常：{data['error']}")
            else:
                lines.append(f"• ADB ({data.get('adb_address')})：{'已连接' if data.get('adb_connected') else '未连接'}（{data.get('resolution')}）")
                lines.append(f"• 前台应用：{data.get('foreground_app')}")
                lines.append(f"• 桌面版 MAA.exe：{'运行中（已保护互斥）' if data.get('maa_gui_exe_running') else '未运行'}")
                if data.get("mock_mode"):
                    lines.append("• 模式：Mock 模拟模式")

        recent = self.tasks.list_recent(limit=3)
        if recent:
            lines.append("• 最近任务：")
            for item in recent:
                lines.append(f"  - [{item['task_id']}] {item['name']} => {item['status']}")

        return AgentReply(text="\n".join(lines))

    async def _cmd_shot(self) -> AgentReply:
        if self.arknights is None:
            return AgentReply(text="⚠️ 当前未启用模拟器插件，无法截屏。")
        try:
            cap = await self.arknights.adb.capture_screen(
                max_width=self.config.llm.vision_max_width,
                jpeg_quality=85,
                draw_grid=False,
                save=True,
            )
            img = ImageAttachment(data=cap.vision_jpeg_bytes, mime_type="image/jpeg", label="manual_shot")
            return AgentReply(text=f"📸 当前游戏画面（{cap.width}×{cap.height}）", images=[img])
        except Exception as exc:
            return AgentReply(text=f"❌ 截屏失败：{exc}")
