from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

from autoarkknights.config import LLMConfig

logger = logging.getLogger(__name__)


@dataclass
class ToolCallRequest:
    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str


@dataclass
class LLMResponse:
    content: str
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    finish_reason: str = ""
    usage: dict[str, Any] = field(default_factory=dict)

    def to_assistant_message(self) -> dict[str, Any]:
        msg: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.raw_arguments},
                }
                for tc in self.tool_calls
            ]
        return msg


class OpenAICompatClient:
    """Minimal, resilient async client for any OpenAI-compatible Chat Completions endpoint."""

    def __init__(
        self,
        config: LLMConfig,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self._external_client = http_client

    def _endpoint_url(self) -> str:
        base = self.config.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    async def chat_completions(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        if not self.config.api_key:
            raise RuntimeError("LLM api_key is empty. Configure llm.api_key in config.yaml or LLM_API_KEY in .env.")

        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }

        data = await self._post_with_retry(self._endpoint_url(), payload, headers)
        return self._parse_response(data)

    async def _post_with_retry(
        self,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        max_retries: int = 2,
    ) -> dict[str, Any]:
        last_err: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                if self._external_client is not None:
                    resp = await self._external_client.post(
                        url,
                        json=payload,
                        headers=headers,
                        timeout=self.config.timeout_seconds,
                    )
                else:
                    async with httpx.AsyncClient(timeout=self.config.timeout_seconds) as client:
                        resp = await client.post(url, json=payload, headers=headers)

                if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_retries:
                    backoff = 1.5 * (attempt + 1)
                    logger.warning("LLM API transient HTTP %s, retrying in %.1fs...", resp.status_code, backoff)
                    await asyncio.sleep(backoff)
                    continue

                if resp.status_code >= 400:
                    raise RuntimeError(f"LLM API HTTP {resp.status_code}: {resp.text[:500]}")

                return resp.json()
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = exc
                if attempt < max_retries:
                    backoff = 1.5 * (attempt + 1)
                    logger.warning("LLM API network error (%s), retrying in %.1fs...", exc, backoff)
                    await asyncio.sleep(backoff)
                    continue
                raise RuntimeError(f"LLM API request failed after retries: {exc}") from exc

        raise RuntimeError(f"LLM API request failed: {last_err}")

    @staticmethod
    def _parse_response(data: dict[str, Any]) -> LLMResponse:
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"LLM response contained no choices: {str(data)[:400]}")

        choice = choices[0]
        msg = choice.get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):
            text_parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
            content_str = "\n".join(text_parts)
        else:
            content_str = content or ""

        parsed_calls: list[ToolCallRequest] = []
        for raw_tc in msg.get("tool_calls") or []:
            fn = raw_tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            if isinstance(raw_args, dict):
                args_dict = raw_args
                raw_args_str = json.dumps(raw_args, ensure_ascii=False)
            else:
                raw_args_str = str(raw_args)
                try:
                    args_dict = json.loads(raw_args_str) if raw_args_str.strip() else {}
                    if not isinstance(args_dict, dict):
                        args_dict = {"_value": args_dict}
                except json.JSONDecodeError:
                    args_dict = {}

            parsed_calls.append(
                ToolCallRequest(
                    id=str(raw_tc.get("id") or f"call_{len(parsed_calls) + 1}"),
                    name=str(fn.get("name") or ""),
                    arguments=args_dict,
                    raw_arguments=raw_args_str,
                )
            )

        return LLMResponse(
            content=content_str,
            tool_calls=parsed_calls,
            finish_reason=str(choice.get("finish_reason") or ""),
            usage=data.get("usage") or {},
        )
