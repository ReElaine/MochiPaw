from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from mochipaw.core.plugin import MochiPlugin
from mochipaw.core.types import SessionContext, ToolResult

if TYPE_CHECKING:
    from mochipaw.core.task_manager import TaskRecord

logger = logging.getLogger(__name__)

ToolHandler = Callable[[dict[str, Any], SessionContext], Awaitable[ToolResult] | ToolResult]


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    """Central registry holding tools registered by one or more MochiPlugins."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self._plugins: list[MochiPlugin] = []

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"Duplicate tool name: {spec.name}")
        self._tools[spec.name] = spec

    def register_plugin(self, plugin: MochiPlugin) -> None:
        self._plugins.append(plugin)
        plugin.register_tools(self)

    @property
    def plugins(self) -> list[MochiPlugin]:
        return list(self._plugins)

    def get_plugin(self, name: str) -> MochiPlugin | None:
        target = (name or "").strip().lower()
        return next((p for p in self._plugins if p.name.strip().lower() == target), None)

    def has_mock_plugin(self) -> bool:
        return any(p.is_mock_mode() for p in self._plugins)

    def find_restart_blocker(self) -> str | None:
        for plugin in self._plugins:
            reason = plugin.get_restart_blocker()
            if reason:
                return reason
        return None

    def format_task_callback(self, record: TaskRecord) -> tuple[list[str], str] | None:
        for plugin in self._plugins:
            formatted = plugin.format_task_callback(record)
            if formatted is not None:
                return formatted
        return None

    def combined_help_summaries(self) -> str:
        parts = [p.help_summary().strip() for p in self._plugins if p.help_summary().strip()]
        return "、".join(parts)

    def combined_rules_text(self) -> str:
        parts = [p.rules_text().strip() for p in self._plugins if p.rules_text().strip()]
        return "\n\n".join(parts)

    def list_tool_names(self) -> list[str]:
        return list(self._tools.keys())

    def to_openai_tools(self) -> list[dict[str, Any]]:
        return [spec.to_openai_schema() for spec in self._tools.values()]

    def combined_plugin_prompt(self) -> str:
        addons = [p.system_prompt_addon.strip() for p in self._plugins if p.system_prompt_addon.strip()]
        return "\n\n".join(addons)

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        ctx: SessionContext,
    ) -> ToolResult:
        spec = self._tools.get(name)
        if spec is None:
            return ToolResult(output={"error": f"Unknown tool: {name}"}, is_error=True)
        try:
            result = spec.handler(arguments or {}, ctx)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, ToolResult):
                return result
            return ToolResult(output=result)
        except Exception as exc:
            logger.exception("Tool '%s' failed with args=%s", name, arguments)
            return ToolResult(output={"error": f"{type(exc).__name__}: {exc}"}, is_error=True)

    async def startup_all(self) -> None:
        for plugin in self._plugins:
            await plugin.startup()

    async def shutdown_all(self) -> None:
        for plugin in reversed(self._plugins):
            try:
                await plugin.shutdown()
            except Exception as exc:
                logger.warning("Error shutting down plugin %s: %s", plugin.name, exc)
