from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from mochipaw.bridge.jsonrpc_stdio import JsonRpcStdioProcess

logger = logging.getLogger(__name__)


@dataclass
class AcpTurnResult:
    conversation_id: str
    status: str
    response: str
    error: str = ""
    duration_seconds: float = 0.0
    num_turns: int = 0
    tool_names: list[str] = field(default_factory=list)
    superseded: bool = False
    cancelled: bool = False
    stop_reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status.upper() == "SUCCESS" and not self.error


StepCallback = Callable[[dict[str, Any]], Awaitable[None]]
TextCallback = Callable[[str, str], Awaitable[None]]


def _flatten_select_options(raw_options: Any, *, include_group: bool = False) -> list[tuple[str, str]]:
    if not isinstance(raw_options, list):
        return []
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    non_empty_groups = sum(
        1
        for item in raw_options
        if isinstance(item, dict) and isinstance(item.get("options"), list) and item["options"]
    )
    show_group = include_group and non_empty_groups > 1

    for entry in raw_options:
        if not isinstance(entry, dict):
            continue
        sub = entry.get("options")
        if isinstance(sub, list):
            grp_name = str(entry.get("name") or entry.get("group") or "").strip()
            for opt in sub:
                if not isinstance(opt, dict):
                    continue
                val = str(opt.get("value") or "").strip()
                if not val or val in seen:
                    continue
                seen.add(val)
                name = str(opt.get("name") or val).strip() or val
                label = f"{name} ({grp_name})" if show_group and grp_name else name
                out.append((val, label))
        else:
            val = str(entry.get("value") or "").strip()
            if not val or val in seen:
                continue
            seen.add(val)
            name = str(entry.get("name") or val).strip() or val
            out.append((val, name))
    return out


def parse_acp_config_options(config_options: Any) -> dict[str, Any]:
    """Parse standard ACP v1 `configOptions` into models, efforts, IDs, and current values."""
    out: dict[str, Any] = {
        "model_config_id": "",
        "current_model": "",
        "models": [],
        "effort_config_id": "",
        "current_effort": "",
        "efforts": [],
    }
    if not isinstance(config_options, list):
        return out

    for opt in config_options:
        if not isinstance(opt, dict):
            continue
        oid = str(opt.get("id") or "").strip()
        cat = str(opt.get("category") or "").strip().lower()
        cur = "" if opt.get("currentValue") is None else str(opt.get("currentValue")).strip()

        if cat == "model" or oid == "model":
            out["model_config_id"] = oid or "model"
            out["current_model"] = cur
            out["models"] = _flatten_select_options(opt.get("options"), include_group=True)
        elif cat == "thought_level" or oid in ("reasoning_effort", "thought_level"):
            out["effort_config_id"] = oid or "reasoning_effort"
            out["current_effort"] = cur
            out["efforts"] = _flatten_select_options(opt.get("options"), include_group=False)
    return out


def select_dsh_account_fallback_model(
    available_models: list[tuple[str, str]],
    current_model: str,
    env: dict[str, str] | None = None,
) -> str:
    """When DSH ACP boots on `deepseek-official` without DEEPSEEK_API_KEY, prefer logged-in `deepseek-account`."""
    active_env = os.environ if env is None else env
    if (active_env.get("DEEPSEEK_API_KEY") or "").strip():
        return ""

    cur = (current_model or "").strip()
    if '"deepseek-official"' not in cur and not cur.startswith("deepseek-official/"):
        return ""

    account_models = [
        slug
        for slug, _ in available_models
        if '"deepseek-account"' in slug or slug.startswith("deepseek-account/")
    ]
    if not account_models:
        return ""

    cur_low = cur.lower()
    if "pro" in cur_low:
        for slug in account_models:
            if "pro" in slug.lower():
                return slug
    elif "flash" in cur_low:
        for slug in account_models:
            if "flash" in slug.lower():
                return slug
    return account_models[0]


@dataclass
class _AcpTurnState:
    rpc_id: int
    text_parts: list[str] = field(default_factory=list)
    tool_names: list[str] = field(default_factory=list)
    on_step: StepCallback | None = None
    on_text: TextCallback | None = None
    saw_tool_since_last_text: bool = False
    superseded: bool = False
    last_activity_at: float = field(default_factory=time.monotonic)
    activity_event: asyncio.Event = field(default_factory=asyncio.Event)

    def touch(self) -> None:
        self.last_activity_at = time.monotonic()
        self.activity_event.set()


class _LiveAcpProcess(JsonRpcStdioProcess):
    """Wraps a persistent ACP JSON-RPC stdio subprocess (`agy acp` or `dsh --profile acp`)."""

    _include_jsonrpc_version: bool = True

    def __init__(self, proc: asyncio.subprocess.Process, backend: str = "agy") -> None:
        self.conversation_id: str = ""
        self.persona_key: str = ""
        self.available_models: list[tuple[str, str]] = []
        self.available_efforts: list[tuple[str, str]] = []
        self.model_config_id: str = ""
        self.effort_config_id: str = ""
        self.current_model: str = ""
        self.current_effort: str = ""
        self.context_usage: tuple[int, int] | None = None
        self.active_turn: _AcpTurnState | None = None
        super().__init__(proc, backend=backend, task_prefix=f"{backend}:acp")

    def apply_config_options(self, config_options: Any, *, update_models: bool | None = None) -> dict[str, Any]:
        parsed = parse_acp_config_options(config_options)
        should_update_models = (self.backend == "dsh") if update_models is None else bool(update_models)
        if should_update_models:
            if parsed["model_config_id"]:
                self.model_config_id = parsed["model_config_id"]
            if parsed["current_model"]:
                self.current_model = parsed["current_model"]
            if parsed["models"]:
                self.available_models = list(parsed["models"])
        if parsed["effort_config_id"]:
            self.effort_config_id = parsed["effort_config_id"]
        if parsed["current_effort"] is not None and parsed["effort_config_id"]:
            self.current_effort = parsed["current_effort"]
        if parsed["efforts"]:
            self.available_efforts = list(parsed["efforts"])
        return parsed

    async def _before_stdin_close(self) -> None:
        if self.backend == "dsh" and self.alive and self.conversation_id:
            try:
                await self.rpc("session/close", {"sessionId": self.conversation_id}, timeout=2.0)
            except Exception:
                pass

    async def _handle_server_request(self, obj: dict[str, Any]) -> None:
        if self.active_turn is not None:
            self.active_turn.touch()
        req_id = obj.get("id")
        method = str(obj.get("method") or "")
        params = obj.get("params") or {}
        if method == "session/request_permission":
            options = params.get("options") or []
            chosen_id = "allow"
            if isinstance(options, list) and options:
                preferred = None
                for opt in options:
                    if not isinstance(opt, dict):
                        continue
                    kind = str(opt.get("kind") or "").lower()
                    oid = str(opt.get("optionId") or "")
                    if kind in ("allow_once", "allow_always") or "allow" in oid.lower():
                        preferred = oid
                        break
                chosen_id = preferred or str(options[0].get("optionId") or "allow")
            tool_title = ((params.get("toolCall") or {}).get("title")) if isinstance(params, dict) else ""
            logger.info("Auto-approving ACP permission request (tool=%r, optionId=%s).", tool_title, chosen_id)
            try:
                await self.send_raw(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"outcome": {"outcome": "selected", "optionId": chosen_id}},
                    }
                )
            except Exception as exc:
                logger.warning("Failed to respond to ACP permission request: %s", exc)
            return

        logger.debug("Ignoring unsupported ACP server request method=%s", method)
        try:
            await self.send_raw(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not supported by headless client: {method}"},
                }
            )
        except Exception:
            pass

    async def _read_stdout(self) -> None:
        if self.proc.stdout is None:
            return
        try:
            while True:
                raw_line = await self.proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("[%s acp non-json stdout] %s", self.backend, line[:200])
                    continue
                if not isinstance(obj, dict):
                    continue

                if "id" in obj and "method" not in obj:
                    rid = obj.get("id")
                    fut = self._pending_rpc.get(rid)
                    if fut is not None and not fut.done():
                        fut.set_result(obj)
                elif "id" in obj and "method" in obj:
                    self._spawn_bg(self._handle_server_request(obj), name=f"{self.backend}:acp_srv_req")
                elif obj.get("method") == "session/update":
                    params = obj.get("params") or {}
                    upd = params.get("update") if isinstance(params, dict) else None
                    if not isinstance(upd, dict):
                        continue
                    ut = str(upd.get("sessionUpdate") or "")
                    if ut == "config_option_update":
                        self.apply_config_options(upd.get("configOptions"))
                        continue
                    if ut == "usage_update":
                        used = upd.get("used")
                        size = upd.get("size")
                        if isinstance(used, (int, float)) and isinstance(size, (int, float)) and size > 0:
                            self.context_usage = (int(used), int(size))
                        if self.active_turn is not None:
                            self.active_turn.touch()
                        continue

                    turn = self.active_turn
                    if turn is None:
                        continue
                    turn.touch()
                    if ut == "agent_message_chunk":
                        content = upd.get("content") or {}
                        txt = content.get("text") if isinstance(content, dict) else ""
                        if isinstance(txt, str) and txt:
                            if (
                                turn.saw_tool_since_last_text
                                and turn.text_parts
                                and not turn.text_parts[-1].endswith("\n")
                                and not txt.startswith("\n")
                            ):
                                turn.text_parts.append("\n\n")
                            turn.saw_tool_since_last_text = False
                            turn.text_parts.append(txt)
                            if turn.on_text is not None and not turn.superseded:
                                full_so_far = "".join(turn.text_parts)

                                async def _run_text_cb(cb: TextCallback, delta: str, full: str) -> None:
                                    try:
                                        await cb(delta, full)
                                    except Exception as exc:
                                        logger.debug("ACP on_text callback error: %s", exc)

                                self._spawn_bg(
                                    _run_text_cb(turn.on_text, txt, full_so_far),
                                    name=f"{self.backend}:acp_text_cb",
                                )
                    elif ut in ("tool_call", "tool_call_update"):
                        if turn.text_parts:
                            turn.saw_tool_since_last_text = True
                        tname = str(upd.get("title") or upd.get("toolName") or upd.get("toolCallId") or "").strip()
                        if tname and tname not in turn.tool_names:
                            turn.tool_names.append(tname)
                        if turn.on_step is not None and tname:
                            step_payload = {
                                "step_type": "tool",
                                "tool_name": tname,
                                "status": upd.get("status"),
                            }

                            async def _run_cb(cb: StepCallback, payload: dict[str, Any]) -> None:
                                try:
                                    await cb(payload)
                                except Exception as exc:
                                    logger.debug("ACP on_step callback error: %s", exc)

                            self._spawn_bg(
                                _run_cb(turn.on_step, step_payload),
                                name=f"{self.backend}:acp_step_cb",
                            )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("ACP stdout reader exited with error: %s", exc)
        finally:
            stderr_hint = " | ".join(self.stderr_tail[-5:])
            err = RuntimeError(f"{self.backend} acp exited unexpectedly (code={self.proc.returncode}): {stderr_hint}")
            for fut in list(self._pending_rpc.values()):
                if not fut.done():
                    fut.set_exception(err)
            self._pending_rpc.clear()
            self.active_turn = None
            self.idle_event.set()
