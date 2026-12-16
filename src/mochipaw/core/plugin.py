from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mochipaw.core.registry import ToolRegistry
    from mochipaw.core.task_manager import TaskRecord


class MochiPlugin(ABC):
    """Base interface for pluggable MochiPaw tool/domain plugins."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Short unique identifier of the plugin, e.g. 'arknights'."""

    @property
    @abstractmethod
    def description(self) -> str:
        """Human-readable summary of what this plugin provides."""

    @property
    def system_prompt_addon(self) -> str:
        """Extra domain knowledge appended to the AI Agent system prompt."""
        return ""

    def ensure_directories(self) -> None:
        """Create plugin-owned runtime directories when the plugin is enabled."""

    def is_mock_mode(self) -> bool:
        """Return True when this plugin is running in mock/dry-run mode."""
        return False

    def help_summary(self) -> str:
        """Short one-line capability hint surfaced in `/help` (optional)."""
        return ""

    def rules_text(self) -> str:
        """Optional domain operational rules injected into supporting backends."""
        return ""

    def get_restart_blocker(self) -> str | None:
        """Return a human-readable reason blocking non-forced `/restart` or `/update`, if any."""
        return None

    def format_task_callback(self, record: TaskRecord) -> tuple[list[str], str] | None:
        """Format plugin-specific background task callback `(extra_lines, instructions)` or return None."""
        del record
        return None

    def check_environment(self) -> list[str]:
        """Return human-readable environment diagnostic lines printed by `mochipaw check`."""
        return []

    @abstractmethod
    def register_tools(self, registry: ToolRegistry) -> None:
        """Register all tools provided by this plugin into the shared ToolRegistry."""

    async def startup(self) -> None:
        """Optional async lifecycle hook executed on application start."""

    async def shutdown(self) -> None:
        """Optional async lifecycle hook executed on application shutdown."""


__all__ = ["MochiPlugin"]
