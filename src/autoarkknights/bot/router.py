from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any, Callable

from autoarkknights.bridge.lifecycle import (
    RestartNotice,
    find_git_repo_root,
    get_git_head_info,
    run_git_pull_ff_only,
    save_restart_notice,
    sync_dependencies_if_needed,
)
from autoarkknights.bridge.plugin_installer import install_agy_plugin
from autoarkknights.config import AppConfig
from autoarkknights.core.agent import GameAgent
from autoarkknights.core.registry import ToolRegistry
from autoarkknights.core.task_manager import TaskManager
from autoarkknights.core.types import AgentReply, ImageAttachment, SessionContext
from autoarkknights.games.arknights.plugin import ArknightsPlugin
from autoarkknights.games.emulator.mumu import is_windows_process_running

logger = logging.getLogger(__name__)

HELP_TEXT = """🤖 AutoArkKnights 助手使用指南

【快捷指令（秒回，不消耗 AI Token）】
• /help            查看本帮助
• /status          查看模拟器、MAA 占用与后台任务状态
• /shot            立即截取当前游戏实时画面发给你
• /stop            立即中止当前运行中的抄作业/日常任务
• /restart [force] 优雅重启服务（仅白名单管理员）
• /update [force]  拉取最新代码 + 同步插件 + 自动重启（仅白名单管理员）
• /clear           清空当前会话的 AI 对话记忆
• /model           查看当前接入的大模型与已加载工具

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
        config_path: Path | str = "config.yaml",
        repo_dir: Path | str | None = None,
        on_restart_requested: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self.agent = agent
        self.registry = registry
        self.tasks = task_manager
        self.arknights = arknights_plugin
        self._config_path = Path(config_path)
        self._repo_dir = Path(repo_dir).resolve() if repo_dir is not None else find_git_repo_root(Path.cwd())
        self._on_restart_requested = on_restart_requested
        self._restart_lock = asyncio.Lock()
        self._restart_in_progress: bool = False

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
            cmd, arg = cmd_pair
            handled = await self._handle_command(cmd, arg, ctx)
            if handled is not None:
                return handled

        try:
            return await self.agent.handle_message(text, ctx, user_images=user_images)
        except Exception as exc:
            logger.exception("Agent failed for session %s", ctx.session_id)
            return AgentReply(text=f"❌ AI 处理请求时出错：{type(exc).__name__}: {exc}")

    def _is_admin_ctx(self, ctx: SessionContext) -> bool:
        if ctx.session_id == "cli:local":
            return True
        return ctx.user_id is not None and ctx.user_id in self.config.onebot.allowed_users

    def _check_restart_blockers(self) -> str | None:
        active = self.tasks.active_task()
        if active is not None:
            return f"后台任务正在运行：[{active.task_id}] {active.name}"
        if not self.config.arknights.mock_mode and is_windows_process_running("MAA.exe"):
            return "桌面版 MAA.exe 正在运行中"
        return None

    def _schedule_restart_callback(self, delay: float = 0.25) -> None:
        cb = self._on_restart_requested
        if cb is None:
            return

        async def _fire() -> None:
            await asyncio.sleep(delay)
            cb()

        asyncio.create_task(_fire(), name="router:trigger_restart")

    async def _handle_command(self, cmd: str, arg: str, ctx: SessionContext) -> AgentReply | None:
        if cmd in ("help", "h", "帮助"):
            return AgentReply(text=HELP_TEXT)

        if cmd in ("clear", "reset", "新对话"):
            self.agent.sessions.clear(ctx.session_id)
            return AgentReply(text="🧹 已清空当前会话的对话记忆。")

        if cmd in ("stop", "cancel", "停止"):
            ok, msg = await self.tasks.cancel_task()
            icon = "⏹️" if ok else "ℹ️"
            return AgentReply(text=f"{icon} {msg}")

        if cmd in ("restart", "重启"):
            return await self._cmd_restart(arg, ctx)

        if cmd in ("update", "更新服务"):
            return await self._cmd_update(arg, ctx)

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

    async def _cmd_restart(self, arg: str, ctx: SessionContext) -> AgentReply:
        if not self._is_admin_ctx(ctx):
            return AgentReply(text="⛔ 权限不足：仅 allowed_users 白名单管理员可执行 /restart。")

        tokens = {t.lower() for t in arg.split() if t.strip()}
        force = bool(tokens & {"force", "-f", "--force", "强制"})

        async with self._restart_lock:
            if self._restart_in_progress:
                return AgentReply(text="⏳ 服务正在重启中，请勿重复触发。")
            if not force:
                blocker = self._check_restart_blockers()
                if blocker:
                    return AgentReply(text=f"⚠️ 当前有任务未完成（{blocker}），如需强制重启请发 /restart force。")
            if self._on_restart_requested is None:
                return AgentReply(text="ℹ️ 当前运行模式未挂载自动重启守护，请手动重启进程。")

            prev_commit, _ = get_git_head_info(self._repo_dir)
            save_restart_notice(
                self.config.runtime.data_dir,
                RestartNotice(
                    trigger="restart",
                    user_id=ctx.user_id,
                    group_id=ctx.group_id,
                    prev_commit=prev_commit,
                    force=force,
                    requested_at=time.time(),
                ),
            )
            self._restart_in_progress = True
            self._schedule_restart_callback()
            return AgentReply(text="🔄 正在重启服务，请稍候…")

    async def _cmd_update(self, arg: str, ctx: SessionContext) -> AgentReply:
        if not self._is_admin_ctx(ctx):
            return AgentReply(text="⛔ 权限不足：仅 allowed_users 白名单管理员可执行 /update。")

        tokens = {t.lower() for t in arg.split() if t.strip()}
        force = bool(tokens & {"force", "-f", "--force", "强制"})

        async with self._restart_lock:
            if self._restart_in_progress:
                return AgentReply(text="⏳ 服务正在更新/重启中，请勿重复触发。")
            if not force:
                blocker = self._check_restart_blockers()
                if blocker:
                    return AgentReply(text=f"⚠️ 当前有任务未完成（{blocker}），如需强制更新请发 /update force。")

            repo_root = self._repo_dir or find_git_repo_root(Path.cwd())
            if repo_root is None:
                return AgentReply(text="❌ 未定位到 Git 仓库根目录，无法执行 /update。")

            self._restart_in_progress = True
            res = await run_git_pull_ff_only(repo_root, proxy_url=self.config.agy_bridge.proxy_url, timeout=60.0)
            if not res.ok:
                self._restart_in_progress = False
                return AgentReply(text=f"❌ 拉取更新失败，已中止更新：\n{res.error_output[:1200]}")
            if not res.updated:
                self._restart_in_progress = False
                return AgentReply(text=f"✅ 当前已是最新版本 {res.new_oneline or res.new_commit}，无需重启。")

            plugin_note = ""
            plugin_synced = False
            try:
                install_agy_plugin(config=self.config, config_path=self._config_path, mode="http")
                plugin_synced = True
                plugin_note = "✅ AGY 插件与规则已同步"
            except Exception as exc:
                plugin_note = f"⚠️ 插件同步警告：{exc}"

            deps_note = ""
            if res.deps_changed:
                _, deps_note = await sync_dependencies_if_needed(repo_root, proxy_url=self.config.agy_bridge.proxy_url)

            lines = [f"⬆️ 已拉取最新代码（{res.old_commit} → {res.new_commit}）："]
            if res.commits_summary:
                lines.append(res.commits_summary[:600])
            if plugin_note:
                lines.append(plugin_note)
            if deps_note:
                lines.append(f"📦 {deps_note}")

            if self._on_restart_requested is not None:
                save_restart_notice(
                    self.config.runtime.data_dir,
                    RestartNotice(
                        trigger="update",
                        user_id=ctx.user_id,
                        group_id=ctx.group_id,
                        prev_commit=res.old_commit,
                        target_commit=res.new_commit,
                        commits_summary=res.commits_summary,
                        plugin_synced=plugin_synced,
                        deps_note=deps_note,
                        force=force,
                        requested_at=time.time(),
                    ),
                )
                self._schedule_restart_callback()
                lines.append("🔄 正在重启服务以生效，请稍候…")
            else:
                self._restart_in_progress = False
                lines.append("ℹ️ 当前运行模式未挂载自动重启守护，请手动重启以加载新代码。")
            return AgentReply(text="\n".join(lines))
