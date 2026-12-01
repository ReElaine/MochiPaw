from __future__ import annotations

import asyncio
import copy
from typing import Any


class ConversationSession:
    """Per-chat conversation history with tool-call-safe trimming and image budget control."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.lock = asyncio.Lock()
        self.messages: list[dict[str, Any]] = []

    def append(self, message: dict[str, Any]) -> None:
        self.messages.append(message)

    def clear(self) -> None:
        self.messages.clear()

    def trim(self, max_messages: int) -> None:
        if max_messages <= 0 or len(self.messages) <= max_messages:
            return
        start = len(self.messages) - max_messages
        # Advance start index until we land on a clean user message boundary
        # so we never orphan a 'tool' response without its preceding assistant tool_calls.
        while start < len(self.messages):
            msg = self.messages[start]
            if msg.get("role") == "user":
                break
            start += 1
        if start < len(self.messages):
            self.messages = self.messages[start:]

    def build_llm_messages(
        self,
        system_prompt: str,
        max_messages: int = 30,
        max_images: int = 2,
    ) -> list[dict[str, Any]]:
        self.trim(max_messages)
        cloned = copy.deepcopy(self.messages)

        # Keep only the most recent `max_images` image_url blocks to control token usage.
        image_positions: list[tuple[int, int]] = []
        for msg_idx, msg in enumerate(cloned):
            content = msg.get("content")
            if isinstance(content, list):
                for part_idx, part in enumerate(content):
                    if isinstance(part, dict) and part.get("type") == "image_url":
                        image_positions.append((msg_idx, part_idx))

        if len(image_positions) > max_images:
            to_fold = image_positions[: len(image_positions) - max_images]
            for msg_idx, part_idx in to_fold:
                cloned[msg_idx]["content"][part_idx] = {
                    "type": "text",
                    "text": "[早期截图已折叠以节省 Token]",
                }

        return [{"role": "system", "content": system_prompt}, *cloned]


class SessionStore:
    def __init__(self) -> None:
        self._sessions: dict[str, ConversationSession] = {}

    def get(self, session_id: str) -> ConversationSession:
        sess = self._sessions.get(session_id)
        if sess is None:
            sess = ConversationSession(session_id)
            self._sessions[session_id] = sess
        return sess

    def clear(self, session_id: str) -> None:
        sess = self._sessions.get(session_id)
        if sess is not None:
            sess.clear()
