from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ChannelStream(Protocol):
    """Incremental outbound reply stream (e.g. QQ native C2C streaming Markdown)."""

    @property
    def has_sent_chunks(self) -> bool:
        ...

    async def update(self, full_text: str) -> None:
        ...

    async def complete(self, final_text: str | None = None) -> bool:
        ...

    def cancel(self) -> None:
        ...


@runtime_checkable
class MessageChannel(Protocol):
    """Minimal messaging channel contract decoupling `AcpQQBridgeService` from a concrete IM client."""

    @property
    def effective_markdown_mode(self) -> str:
        ...

    @property
    def native_markdown_supported(self) -> bool | None:
        ...

    @property
    def effective_streaming_enabled(self) -> bool:
        ...

    @property
    def stream_messages_supported(self) -> bool | None:
        ...

    def set_streaming_enabled(self, enabled: bool) -> bool:
        ...

    def set_markdown_mode(self, mode: str) -> str:
        ...

    def start_background(self) -> Any:
        ...

    async def close(self) -> None:
        ...

    def can_stream_c2c(
        self,
        user_openid: str,
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
    ) -> bool:
        ...

    def open_c2c_stream(
        self,
        user_openid: str,
        *,
        reply_msg_id: str | None = None,
        event_id: str = "",
        group_openid: str | None = None,
    ) -> ChannelStream | None:
        ...

    async def send_c2c_text(
        self,
        user_openid: str,
        text: str,
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> Any:
        ...

    async def send_c2c_markdown(
        self,
        user_openid: str,
        text: str,
        reply_msg_id: str | None = None,
        mode_override: str | None = None,
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> str:
        ...

    async def send_c2c_image(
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
        ...

    async def send_c2c_image_file(
        self,
        user_openid: str,
        file_path: str | Path,
        caption: str = "",
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> Any:
        ...

    async def send_c2c_local_file(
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
        ...


__all__ = ["ChannelStream", "MessageChannel"]
