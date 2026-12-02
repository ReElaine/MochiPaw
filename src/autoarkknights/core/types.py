from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


@dataclass
class ImageAttachment:
    data: bytes
    mime_type: str = "image/jpeg"
    label: str = ""

    def to_base64(self) -> str:
        return base64.b64encode(self.data).decode("ascii")

    def to_data_url(self) -> str:
        return f"data:{self.mime_type};base64,{self.to_base64()}"


@dataclass
class ToolResult:
    output: str | dict[str, Any] | list[Any]
    images_for_llm: list[ImageAttachment] = field(default_factory=list)
    images_for_user: list[ImageAttachment] = field(default_factory=list)
    is_error: bool = False

    def output_text(self) -> str:
        if isinstance(self.output, str):
            return self.output
        return json.dumps(self.output, ensure_ascii=False, separators=(",", ":"))


NotifyCallback = Callable[[str, list[ImageAttachment]], Awaitable[None]]


@dataclass
class SessionContext:
    session_id: str
    user_id: int | None = None
    group_id: int | None = None
    notify_callback: NotifyCallback | None = None

    async def notify(self, text: str, images: list[ImageAttachment] | None = None) -> None:
        if self.notify_callback is not None:
            await self.notify_callback(text, images or [])


@dataclass
class AgentReply:
    text: str
    images: list[ImageAttachment] = field(default_factory=list)
    tool_calls_used: int = 0
