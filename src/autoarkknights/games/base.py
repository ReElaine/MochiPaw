from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from autoarkknights.core.registry import ToolRegistry


class GamePlugin(ABC):
    """Base interface for pluggable game modules (Arknights today, other games later)."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Short unique identifier of the plugin, e.g. 'arknights'."""

    @property
    @abstractmethod
    def description(self) -> str:
        """Human-readable summary of what this game plugin supports."""

    @property
    def system_prompt_addon(self) -> str:
        """Extra domain knowledge appended to the AI Agent system prompt."""
        return ""

    @abstractmethod
    def register_tools(self, registry: ToolRegistry) -> None:
        """Register all tools provided by this game plugin into the shared ToolRegistry."""

    async def startup(self) -> None:
        """Optional async lifecycle hook executed on application start."""

    async def shutdown(self) -> None:
        """Optional async lifecycle hook executed on application shutdown."""
