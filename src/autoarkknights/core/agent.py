from __future__ import annotations

import logging
from typing import Any

from autoarkknights.config import LLMConfig
from autoarkknights.core.registry import ToolRegistry
from autoarkknights.core.session import SessionStore
from autoarkknights.core.types import AgentReply, ImageAttachment, SessionContext
from autoarkknights.llm.openai_client import OpenAICompatClient

logger = logging.getLogger(__name__)

BASE_SYSTEM_PROMPT = """你是一个运行在用户挂机物理机上的智能游戏自动化助手（AutoArkKnights），用户通过 QQ 与你实时对话并指挥你操控游戏。

核心行为规范：
1. 始终先基于工具查询真实状态（模拟器状态、截图、日志、配置），严禁猜测或编造执行结果。
2. 当需要点击游戏界面时，先调用 `screen_capture(draw_grid=True)` 观察带 0~1000 归一化网格的画面，再用 `screen_tap` / `screen_swipe` 的归一化坐标精准操作。
3. 耗时任务（例如自动抄作业、日常清体力）通过后台任务工具发起，发起后立即简明告知用户任务 ID 和预计内容，不要反复空等阻塞对话；任务完成后系统会自动推送结果到 QQ。
4. 如果检测到桌面版 `MAA.exe` 正在运行（例如 Windows 定时日常），不要强行覆盖配置或并发抢占模拟器，先如实告知用户。
5. 回复要简洁、清楚、适合手机 QQ 阅读（多用短段落和要点，避免无意义的长篇大论）。"""


class GameAgent:
    """Multimodal OpenAI-compatible tool-calling agent."""

    def __init__(
        self,
        llm_config: LLMConfig,
        llm_client: OpenAICompatClient,
        registry: ToolRegistry,
        sessions: SessionStore | None = None,
    ) -> None:
        self.config = llm_config
        self.llm = llm_client
        self.registry = registry
        self.sessions = sessions or SessionStore()

    def build_system_prompt(self) -> str:
        parts = [BASE_SYSTEM_PROMPT]
        plugin_addon = self.registry.combined_plugin_prompt()
        if plugin_addon:
            parts.append(plugin_addon)
        if self.config.system_prompt_extra.strip():
            parts.append(self.config.system_prompt_extra.strip())
        return "\n\n".join(parts)

    async def handle_message(
        self,
        user_text: str,
        ctx: SessionContext,
        user_images: list[ImageAttachment] | None = None,
    ) -> AgentReply:
        session = self.sessions.get(ctx.session_id)
        async with session.lock:
            user_content: Any
            if user_images:
                blocks: list[dict[str, Any]] = []
                if user_text.strip():
                    blocks.append({"type": "text", "text": user_text.strip()})
                for img in user_images:
                    blocks.append({"type": "image_url", "image_url": {"url": img.to_data_url()}})
                user_content = blocks
            else:
                user_content = user_text.strip()

            session.append({"role": "user", "content": user_content})

            tools_schema = self.registry.to_openai_tools()
            system_prompt = self.build_system_prompt()
            collected_user_images: list[ImageAttachment] = []
            tool_calls_used = 0

            for step in range(self.config.max_tool_steps):
                messages = session.build_llm_messages(
                    system_prompt=system_prompt,
                    max_messages=self.config.max_history_messages,
                    max_images=self.config.max_images_in_context,
                )
                response = await self.llm.chat_completions(messages=messages, tools=tools_schema or None)
                session.append(response.to_assistant_message())

                if not response.tool_calls:
                    reply_text = response.content.strip() or "（已完成操作，无额外文本输出）"
                    return AgentReply(
                        text=reply_text,
                        images=collected_user_images,
                        tool_calls_used=tool_calls_used,
                    )

                pending_vision_images: list[ImageAttachment] = []
                for tc in response.tool_calls:
                    tool_calls_used += 1
                    logger.info("[%s] Step %d executing tool %s(%s)", ctx.session_id, step + 1, tc.name, tc.arguments)
                    result = await self.registry.execute(tc.name, tc.arguments, ctx)
                    session.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": result.output_text(),
                        }
                    )
                    if result.images_for_llm:
                        pending_vision_images.extend(result.images_for_llm)
                    if result.images_for_user:
                        collected_user_images.extend(result.images_for_user)

                # Inject tool screenshots as a multimodal user observation turn for maximum OpenAI-compat portability.
                if pending_vision_images:
                    obs_blocks: list[dict[str, Any]] = [
                        {
                            "type": "text",
                            "text": "[系统视觉观察] 以下是刚执行的工具返回的游戏画面截图，请结合画面继续决策。",
                        }
                    ]
                    for img in pending_vision_images:
                        obs_blocks.append({"type": "image_url", "image_url": {"url": img.to_data_url()}})
                    session.append({"role": "user", "content": obs_blocks})

            return AgentReply(
                text=f"已达到单轮最大工具调用步数上限（{self.config.max_tool_steps} 步），为防止死循环和过度消耗 Token 已暂停。你可以发送 /shot 查看当前画面或继续指示下一步。",
                images=collected_user_images,
                tool_calls_used=tool_calls_used,
            )
