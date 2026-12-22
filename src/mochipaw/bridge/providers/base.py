from __future__ import annotations

import asyncio
import logging
import shutil
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mochipaw.bridge.acp_process import (
    AcpTurnResult,
    StepCallback,
    TextCallback,
    _AcpTurnState,
    _LiveAcpProcess,
)
from mochipaw.bridge.codex_app_server import _LiveCodexAppServerProcess
from mochipaw.bridge.process_utils import (
    build_subprocess_env,
    wait_with_activity,
    windows_no_window_kwargs,
)
from mochipaw.config import validate_mcp_server_name

if TYPE_CHECKING:
    from mochipaw.bridge.acp_runner import AcpRunner
    from mochipaw.config import AcpBridgeConfig

logger = logging.getLogger(__name__)

LiveProviderProcess = _LiveAcpProcess | _LiveCodexAppServerProcess


@dataclass(frozen=True)
class ProviderCapabilities:
    supports_steering: bool = False
    supports_usage_cli: bool = False
    supports_account_usage: bool = False
    supports_compact: bool = True
    supports_dynamic_mcp: bool = False
    requires_plugin_sync: bool = False
    uses_codex_protocol: bool = False
    default_effort_config_id: str = ""
    update_models_on_config_options: bool = False
    plugin_sync_skip_note: str = ""


def check_command_argv_available(argv: list[str]) -> bool:
    """Return True if a resolved command argv (including Windows `cmd.exe /c <target>`) exists."""
    if not argv:
        return False
    head = argv[0]
    head_ok = bool(head and (Path(head).is_file() or shutil.which(head) is not None))
    if head_ok and Path(head).name.lower() == "cmd.exe" and len(argv) >= 3:
        target = argv[2]
        head_ok = bool(target and (Path(target).is_file() or shutil.which(target) is not None))
    return head_ok


def match_model_value(target: str, available_models: list[tuple[str, str]]) -> str:
    """Resolve a user-supplied model slug/label against available `(value, display)` pairs."""
    t = (target or "").strip()
    if not t or not available_models:
        return t
    values = [s for s, _ in available_models]
    if t in values:
        return t
    t_low = t.lower()
    exact = [s for s, d in available_models if s.lower() == t_low or d.lower() == t_low]
    if len(exact) == 1:
        return exact[0]
    partial = [s for s, d in available_models if t_low in s.lower() or t_low in d.lower()]
    if len(partial) == 1:
        return partial[0]
    return t


class AgentProvider(ABC):
    """Contract encapsulating protocol, discovery, and session details for one agent CLI backend."""

    id: str
    display_name: str
    aliases: tuple[str, ...] = ()
    capabilities: ProviderCapabilities = ProviderCapabilities()
    persona_fallback_keys: tuple[str, ...] = ("default",)
    default_efforts: tuple[tuple[str, str], ...] = ()
    legacy_unscoped_storage: bool = False
    default_unscoped_personas: tuple[str, ...] = ("default",)
    prewarm_log_label: str = ""

    def format_storage_base_key(self, session_key: str) -> str:
        if self.legacy_unscoped_storage:
            return session_key
        return f"{session_key}::backend:{self.id}"

    def format_conv_storage_key(self, session_key: str, persona_key: str = "") -> str:
        base = self.format_storage_base_key(session_key)
        if not persona_key or persona_key in self.default_unscoped_personas:
            return base
        return f"{base}::persona:{persona_key}"

    @abstractmethod
    def resolve_base_command(self, config: AcpBridgeConfig) -> list[str]:
        ...

    @abstractmethod
    def check_available(self, config: AcpBridgeConfig) -> tuple[bool, str]:
        ...

    @abstractmethod
    def matches_live(self, live: Any, expected_persona: str) -> bool:
        ...

    @abstractmethod
    async def spawn_and_init(self, runner: AcpRunner, session_key: str) -> LiveProviderProcess:
        ...

    @abstractmethod
    def available_efforts(self, runner: AcpRunner, session_key: str | None = None) -> list[tuple[str, str]]:
        ...

    @abstractmethod
    async def list_models(
        self,
        runner: AcpRunner,
        *,
        session_key: str | None = None,
        force_refresh: bool = False,
        now: float,
    ) -> list[tuple[str, str]]:
        ...

    @abstractmethod
    async def get_default_model(
        self,
        runner: AcpRunner,
        *,
        session_key: str | None = None,
    ) -> tuple[str, str]:
        ...

    @abstractmethod
    async def apply_model_hot(
        self,
        runner: AcpRunner,
        live: Any,
        model_slug: str,
        session_key: str,
    ) -> bool:
        """Apply model change in-place if possible; return False to recycle the process."""
        ...

    @abstractmethod
    async def apply_effort_hot(
        self,
        runner: AcpRunner,
        live: Any,
        effort_val: str,
        session_key: str,
    ) -> bool:
        """Apply effort change in-place if possible; return False to recycle the process."""
        ...

    @abstractmethod
    async def ask(
        self,
        runner: AcpRunner,
        session_key: str,
        prompt: str,
        *,
        allow_steer: bool = True,
        on_step: StepCallback | None = None,
        on_text: TextCallback | None = None,
        timeout_override: float | None = None,
        cancel_grace_seconds: float = 3.0,
    ) -> AcpTurnResult:
        ...

    @abstractmethod
    async def compact(
        self,
        runner: AcpRunner,
        session_key: str,
        conv_id: str,
        before: tuple[int, int] | None,
        *,
        timeout: float = 180.0,
    ) -> dict[str, Any] | None:
        """Compact active conversation. Return a result dict on skip/error, or None on success."""
        ...

    @abstractmethod
    async def interrupt_live(self, live: Any) -> bool | None:
        """Attempt graceful turn interrupt. Returns True=interrupted, False=idle, None=fallback to kill."""
        ...

    def read_fallback_context_usage(
        self,
        runner: AcpRunner,
        session_key: str,
        live: Any,
    ) -> tuple[int, int] | None:
        return None

    async def get_account_usage(self, runner: AcpRunner, session_key: str | None = None) -> dict[str, Any]:
        raise NotImplementedError(f"{self.display_name} does not support structured account usage queries.")

    def invalidate_cache(self, runner: AcpRunner) -> None:
        return None


class BaseAcpProvider(AgentProvider, ABC):
    """Shared lifecycle implementation for ACP JSON-RPC stdio backends (AGY, DSH, etc.)."""

    def matches_live(self, live: Any, expected_persona: str) -> bool:
        return (
            isinstance(live, _LiveAcpProcess)
            and live.alive
            and bool(live.conversation_id)
            and live.backend == self.id
            and live.persona_key == expected_persona
        )

    @abstractmethod
    def build_acp_command(
        self,
        runner: AcpRunner,
        *,
        persona_key: str = "",
        persona_prompt: str = "",
    ) -> list[str]:
        ...

    def build_acp_mcp_servers(self, runner: AcpRunner) -> list[dict[str, Any]]:
        if not self.capabilities.supports_dynamic_mcp:
            return []
        servers: list[dict[str, Any]] = []
        if runner._mcp_url:
            headers: list[dict[str, str]] = []
            if runner._mcp_token:
                headers.append({"name": "Authorization", "value": f"Bearer {runner._mcp_token}"})
            servers.append(
                {
                    "name": "mochipaw",
                    "type": "http",
                    "url": runner._mcp_url,
                    "headers": headers,
                }
            )
        for raw_name, srv in (runner.effective_external_mcp_servers() or {}).items():
            if not srv.enabled:
                continue
            name = validate_mcp_server_name(raw_name)
            transport = srv.effective_transport()
            if transport == "http" and srv.url.strip():
                ext_headers = [{"name": k, "value": v} for k, v in (srv.headers or {}).items()]
                token = (srv.bearer_token or "").strip()
                if token and not any(h["name"].lower() == "authorization" for h in ext_headers):
                    ext_headers.append({"name": "Authorization", "value": f"Bearer {token}"})
                servers.append(
                    {
                        "name": name,
                        "type": "http",
                        "url": srv.url.strip(),
                        "headers": ext_headers,
                    }
                )
            elif transport == "stdio" and srv.command.strip():
                env_list = [{"name": k, "value": v} for k, v in (srv.env or {}).items()]
                servers.append(
                    {
                        "name": name,
                        "type": "stdio",
                        "command": srv.command.strip(),
                        "args": list(srv.args or []),
                        "env": env_list,
                    }
                )
        return servers

    def build_session_meta(self, persona_prompt: str, *, rules_text: str = "") -> dict[str, Any] | None:
        del persona_prompt, rules_text
        return None

    def on_config_options_applied(self, runner: AcpRunner, live: _LiveAcpProcess) -> None:
        return None

    async def before_model_select(self, runner: AcpRunner, live: _LiveAcpProcess, *, sid: str) -> None:
        return None

    async def on_no_model_override(
        self,
        runner: AcpRunner,
        live: _LiveAcpProcess,
        *,
        env: dict[str, str],
    ) -> None:
        return None

    def on_after_compact(self, live: _LiveAcpProcess, prev_usage: tuple[int, int] | None) -> None:
        return None

    def _get_live_model_override_flag(self, runner: AcpRunner, live: _LiveAcpProcess) -> bool:
        if live.backend != runner.backend:
            return False
        return bool(live.current_model and runner.config.model.strip() == live.current_model)

    def cache_config_metadata(self, runner: AcpRunner, live: _LiveAcpProcess) -> None:
        b = (live.backend or self.id).strip().lower()
        if live.available_models:
            runner._cached_models_by_backend[b] = list(live.available_models)
            runner._cached_models_ts_by_backend[b] = time.monotonic()
        if live.current_model and not self._get_live_model_override_flag(runner, live):
            runner._cached_default_model_by_backend[b] = live.current_model
        elif live.current_model and not runner._cached_default_model_by_backend.get(b):
            runner._cached_default_model_by_backend[b] = live.current_model
        if live.available_efforts:
            runner._cached_efforts_by_backend[b] = list(live.available_efforts)

    async def apply_live_model(self, runner: AcpRunner, live: _LiveAcpProcess, model_val: str) -> None:
        resolved = match_model_value(model_val, live.available_models)
        if live.model_config_id:
            resp = await live.rpc(
                "session/set_config_option",
                {"sessionId": live.conversation_id, "configId": live.model_config_id, "value": resolved},
                timeout=15.0,
            )
            if "error" in resp:
                raise RuntimeError(str(resp["error"]))
            res_body = resp.get("result") or {}
            if isinstance(res_body, dict) and "configOptions" in res_body:
                live.apply_config_options(res_body.get("configOptions"), update_models=True)
                self.cache_config_metadata(runner, live)
            else:
                live.current_model = resolved
            return

        resp = await live.rpc(
            "session/set_model",
            {"sessionId": live.conversation_id, "modelId": resolved},
            timeout=10.0,
        )
        if "error" in resp:
            raise RuntimeError(str(resp["error"]))
        live.current_model = resolved

    async def apply_live_effort(self, runner: AcpRunner, live: _LiveAcpProcess, effort_val: str) -> None:
        cfg_id = live.effort_config_id or self.capabilities.default_effort_config_id or "thought_level"
        resp = await live.rpc(
            "session/set_config_option",
            {"sessionId": live.conversation_id, "configId": cfg_id, "value": effort_val},
            timeout=15.0,
        )
        if "error" in resp:
            raise RuntimeError(str(resp["error"]))
        res_body = resp.get("result") or {}
        if isinstance(res_body, dict) and "configOptions" in res_body:
            live.apply_config_options(
                res_body.get("configOptions"),
                update_models=self.capabilities.update_models_on_config_options,
            )
            self.cache_config_metadata(runner, live)
        else:
            live.current_effort = effort_val

    def available_efforts(self, runner: AcpRunner, session_key: str | None = None) -> list[tuple[str, str]]:
        if session_key:
            live = runner._processes.get(session_key)
            if (
                isinstance(live, _LiveAcpProcess)
                and live.alive
                and live.backend == self.id
                and live.available_efforts
            ):
                return list(live.available_efforts)
        cached = runner._cached_efforts_by_backend.get(self.id)
        if cached:
            return list(cached)
        return list(self.default_efforts)

    async def spawn_and_init(self, runner: AcpRunner, session_key: str) -> _LiveAcpProcess:
        persona_key, persona_disp, persona_prompt = runner.resolve_persona(session_key, backend=self.id)
        cmd = self.build_acp_command(runner, persona_key=persona_key, persona_prompt=persona_prompt)
        cwd = str(Path(runner.config.workdir).resolve()) if runner.config.workdir else str(Path.cwd().resolve())
        env = build_subprocess_env(proxy_url=runner.config.proxy_url)

        logger.info(
            "Spawning %s ACP subprocess: %s (cwd=%s, HTTPS_PROXY=%s)",
            self.display_name,
            " ".join(cmd),
            cwd,
            env.get("HTTPS_PROXY") or "direct",
        )
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            limit=8 * 1024 * 1024,
            **windows_no_window_kwargs(),
        )
        runner._assign_child_to_job(proc.pid)
        runner._track_child_pid(proc.pid, backend=self.id)
        live = _LiveAcpProcess(proc=proc, backend=self.id)
        try:
            init_resp = await live.rpc(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "mochipaw", "version": "1.0"},
                },
                timeout=30.0,
            )
            if "error" in init_resp:
                raise RuntimeError(f"ACP initialize failed: {init_resp['error']}")

            conv_key = self.format_conv_storage_key(session_key, persona_key)
            mcp_servers = self.build_acp_mcp_servers(runner)
            meta_arg = self.build_session_meta(persona_prompt, rules_text=runner.remote_rules_text)

            saved_cid = runner._conversations.get(conv_key)
            sess_resp: dict[str, Any] | None = None
            if saved_cid:
                resume_params: dict[str, Any] = {"sessionId": saved_cid, "cwd": cwd, "mcpServers": mcp_servers}
                if meta_arg is not None:
                    resume_params["_meta"] = meta_arg
                res_try = await live.rpc("session/resume", resume_params, timeout=45.0)
                if "error" not in res_try and isinstance(res_try.get("result"), dict):
                    sess_resp = res_try
                else:
                    logger.warning(
                        "ACP session/resume failed for %s (%s); creating a fresh session.",
                        conv_key,
                        res_try.get("error"),
                    )
                    runner._conversations.pop(conv_key, None)
                    runner._save_sessions()

            if sess_resp is None:
                new_params: dict[str, Any] = {"cwd": cwd, "mcpServers": mcp_servers}
                if meta_arg is not None:
                    new_params["_meta"] = meta_arg
                sess_resp = await live.rpc("session/new", new_params, timeout=45.0)
                if "error" in sess_resp:
                    raise RuntimeError(f"ACP session/new failed: {sess_resp['error']}")

            res_body = sess_resp.get("result") or {}
            sid = str(res_body.get("sessionId") or saved_cid or "").strip()
            if not sid:
                raise RuntimeError(f"ACP session response missing sessionId: {res_body}")
            live.conversation_id = sid
            live.persona_key = persona_key
            if persona_key:
                logger.info(
                    "Initialized %s ACP session %s with persona=%s (%s).",
                    self.display_name,
                    sid[:12],
                    persona_disp,
                    persona_key,
                )
            if runner._conversations.get(conv_key) != sid:
                runner._conversations[conv_key] = sid
                runner._save_sessions()

            models_obj = res_body.get("models")
            if isinstance(models_obj, dict):
                avail = models_obj.get("availableModels") or []
                parsed_models: list[tuple[str, str]] = []
                for item in avail:
                    if isinstance(item, dict):
                        mid = str(item.get("modelId") or "").strip()
                        mname = str(item.get("name") or mid).strip()
                        if mid:
                            parsed_models.append((mid, mname))
                if parsed_models:
                    live.available_models = parsed_models
                cur_m = str(models_obj.get("currentModelId") or "").strip()
                if cur_m and not live.current_model:
                    live.current_model = cur_m

            if "configOptions" in res_body:
                live.apply_config_options(
                    res_body.get("configOptions"),
                    update_models=(self.capabilities.update_models_on_config_options or not live.available_models),
                )
                self.on_config_options_applied(runner, live)

            self.cache_config_metadata(runner, live)
            await self.before_model_select(runner, live, sid=sid)

            model_val = runner.effective_model(session_key)
            if model_val:
                try:
                    await self.apply_live_model(runner, live, model_val)
                except Exception as exc:
                    logger.warning("ACP model select(%s) failed: %s", model_val, exc)
            else:
                await self.on_no_model_override(runner, live, env=env)

            effort_val = runner.effective_effort(session_key)
            if effort_val:
                try:
                    await self.apply_live_effort(runner, live, effort_val)
                except Exception as exc:
                    logger.warning("ACP effort select(%s) failed: %s", effort_val, exc)

            return live
        except Exception:
            pid = live.proc.pid
            await live.terminate()
            runner._untrack_child_pid(pid, backend=self.id)
            raise

    async def apply_model_hot(
        self,
        runner: AcpRunner,
        live: Any,
        model_slug: str,
        session_key: str,
    ) -> bool:
        if (
            isinstance(live, _LiveAcpProcess)
            and live.alive
            and live.conversation_id
            and live.backend == self.id
            and model_slug
        ):
            try:
                await self.apply_live_model(runner, live, model_slug)
                logger.info("Hot-switched %s ACP model for %s -> %s", self.display_name, session_key, model_slug)
                return True
            except Exception as exc:
                logger.warning("ACP hot set_model failed (%s); recycling process.", exc)
        return False

    async def apply_effort_hot(
        self,
        runner: AcpRunner,
        live: Any,
        effort_val: str,
        session_key: str,
    ) -> bool:
        if (
            isinstance(live, _LiveAcpProcess)
            and live.alive
            and live.conversation_id
            and live.backend == self.id
            and effort_val
        ):
            try:
                await self.apply_live_effort(runner, live, effort_val)
                logger.info("Hot-switched %s ACP effort for %s -> %s", self.display_name, session_key, effort_val)
                return True
            except Exception as exc:
                logger.warning("ACP hot set_effort failed (%s); recycling process.", exc)
        return False

    async def ask(
        self,
        runner: AcpRunner,
        session_key: str,
        prompt: str,
        *,
        allow_steer: bool = True,
        on_step: StepCallback | None = None,
        on_text: TextCallback | None = None,
        timeout_override: float | None = None,
        cancel_grace_seconds: float = 3.0,
    ) -> AcpTurnResult:
        live = await runner.ensure_session(session_key, backend=self.id)
        assert isinstance(live, _LiveAcpProcess)
        if not allow_steer or not self.capabilities.supports_steering:
            while live.active_turn is not None and live.alive:
                await live.idle_event.wait()
            live = await runner.ensure_session(session_key, backend=self.id)
            assert isinstance(live, _LiveAcpProcess)

        live.cancel_idle_timer()
        rid = live.alloc_rpc_id()
        turn = _AcpTurnState(rpc_id=rid, on_step=on_step, on_text=on_text)

        prev = live.active_turn
        if prev is not None:
            prev.superseded = True
            logger.info(
                "Steering active %s ACP turn (prev rpc_id=%d -> new rpc_id=%d) for session=%s.",
                self.display_name,
                prev.rpc_id,
                rid,
                session_key,
            )

        live.active_turn = turn
        live.idle_event.clear()
        runner._busy_keys.add(session_key)
        started = time.monotonic()
        raw_idle = float(timeout_override if timeout_override is not None else runner.config.turn_timeout_seconds)
        idle_timeout = max(0.05, raw_idle)
        max_wall = float(runner.config.turn_max_wall_seconds) if timeout_override is None else 0.0

        rpc_fut: asyncio.Future[dict[str, Any]] | None = None
        try:
            _, rpc_fut = await live.start_rpc(
                "session/prompt",
                {
                    "sessionId": live.conversation_id,
                    "prompt": [{"type": "text", "text": prompt}],
                },
                rpc_id=rid,
            )
            resp = await wait_with_activity(
                rpc_fut,
                get_last_activity=lambda: turn.last_activity_at,
                activity_event=turn.activity_event,
                idle_timeout=idle_timeout,
                max_wall_timeout=max_wall,
                started=started,
                label=self.display_name,
            )
        except asyncio.TimeoutError:
            duration = time.monotonic() - started
            if turn.superseded:
                return AcpTurnResult(
                    conversation_id=live.conversation_id,
                    status="SUPERSEDED",
                    response="",
                    duration_seconds=duration,
                    tool_names=list(turn.tool_names),
                    superseded=True,
                )
            if live.active_turn is turn and live.alive and live.conversation_id:
                logger.warning(
                    "%s ACP turn timed out after %.1fs (session=%s); sending session/cancel.",
                    self.display_name,
                    duration,
                    session_key,
                )
                try:
                    await live.notify("session/cancel", {"sessionId": live.conversation_id})
                except Exception as exc:
                    logger.debug("ACP session/cancel after timeout failed: %s", exc)
                if cancel_grace_seconds > 0 and rpc_fut is not None and not rpc_fut.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(rpc_fut), timeout=cancel_grace_seconds)
                    except (asyncio.TimeoutError, Exception):
                        pass
                if rpc_fut is not None and rpc_fut.done() and not rpc_fut.cancelled():
                    try:
                        rpc_fut.exception()
                    except Exception:
                        pass
                if rpc_fut is None or not rpc_fut.done():
                    logger.warning(
                        "%s ACP subprocess ignored session/cancel for %.1fs; terminating stuck process (pid=%s).",
                        self.display_name,
                        cancel_grace_seconds,
                        live.proc.pid,
                    )
                    live.discard_rpc(rid)
                    pid = live.proc.pid
                    if runner._processes.get(session_key) is live:
                        runner._processes.pop(session_key, None)
                    await live.terminate()
                    runner._untrack_child_pid(pid, backend=live.backend)
            if live.active_turn is turn:
                live.active_turn = None
                live.idle_event.set()
                runner._busy_keys.discard(session_key)
            if not live.alive:
                live.discard_rpc(rid)
                pid = live.proc.pid
                if runner._processes.get(session_key) is live:
                    runner._processes.pop(session_key, None)
                await live.terminate()
                runner._untrack_child_pid(pid, backend=live.backend)
            raise
        except Exception:
            if live.active_turn is turn:
                live.active_turn = None
                live.idle_event.set()
                runner._busy_keys.discard(session_key)
            if not live.alive:
                live.discard_rpc(rid)
                pid = live.proc.pid
                if runner._processes.get(session_key) is live:
                    runner._processes.pop(session_key, None)
                await live.terminate()
                runner._untrack_child_pid(pid, backend=live.backend)
            raise
        finally:
            if rpc_fut is not None and rpc_fut.done() and not rpc_fut.cancelled():
                try:
                    rpc_fut.exception()
                except Exception:
                    pass
            live.discard_rpc(rid)

        duration = time.monotonic() - started
        is_current = live.active_turn is turn
        if is_current:
            live.active_turn = None
            live.idle_event.set()
            runner._busy_keys.discard(session_key)
            live.last_used_at = time.monotonic()

        if turn.superseded:
            return AcpTurnResult(
                conversation_id=live.conversation_id,
                status="SUPERSEDED",
                response="",
                duration_seconds=duration,
                tool_names=list(turn.tool_names),
                superseded=True,
            )

        if "error" in resp:
            err_obj = resp["error"]
            err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
            if is_current and runner._processes.get(session_key) is live:
                runner._processes.pop(session_key, None)
                await live.close_gracefully(wait_timeout=3.0)
            return AcpTurnResult(
                conversation_id=live.conversation_id,
                status="ERROR",
                response="".join(turn.text_parts).strip(),
                error=str(err_msg or "ACP prompt error"),
                duration_seconds=duration,
                tool_names=list(turn.tool_names),
            )

        res = resp.get("result") or {}
        stop_reason = str(res.get("stopReason") or "end_turn").strip().lower() or "end_turn"
        final_text = "".join(turn.text_parts).strip()

        if stop_reason == "cancelled":
            if is_current:
                runner._schedule_idle_close(session_key, live)
            return AcpTurnResult(
                conversation_id=live.conversation_id,
                status="CANCELLED",
                response=final_text,
                duration_seconds=duration,
                tool_names=list(turn.tool_names),
                cancelled=True,
                stop_reason=stop_reason,
            )

        res_error = str(res.get("error") or "").strip() if isinstance(res, dict) else ""
        needs_verify = bool(
            isinstance(res, dict) and (res.get("verificationRequired") or res.get("requiresVerification"))
        )
        non_success_reasons = {
            "refusal",
            "error",
            "failed",
            "interrupted",
            "aborted",
            "rejected",
            "permission_required",
            "verification_required",
            "auth_required",
        }
        if stop_reason in non_success_reasons or needs_verify or res_error:
            if is_current:
                runner._schedule_idle_close(session_key, live)
            err_detail = res_error or (
                "verification_required" if needs_verify else f"ACP turn stopped with stopReason={stop_reason}"
            )
            logger.warning(
                "%s ACP turn ended without normal completion (session=%s, stopReason=%s, detail=%s).",
                self.display_name,
                session_key,
                stop_reason,
                err_detail,
            )
            return AcpTurnResult(
                conversation_id=live.conversation_id,
                status="ERROR",
                response=final_text,
                error=err_detail,
                duration_seconds=duration,
                tool_names=list(turn.tool_names),
                stop_reason=stop_reason,
            )

        if stop_reason not in ("end_turn", "max_tokens", "max_turn_requests"):
            logger.info(
                "%s ACP turn completed with non-standard stopReason=%s (session=%s).",
                self.display_name,
                stop_reason,
                session_key,
            )

        if is_current:
            runner._schedule_idle_close(session_key, live)

        return AcpTurnResult(
            conversation_id=live.conversation_id,
            status="SUCCESS",
            response=final_text,
            duration_seconds=duration,
            num_turns=1,
            tool_names=list(turn.tool_names),
            stop_reason=stop_reason,
        )

    async def compact(
        self,
        runner: AcpRunner,
        session_key: str,
        conv_id: str,
        before: tuple[int, int] | None,
        *,
        timeout: float = 180.0,
    ) -> dict[str, Any] | None:
        live = await runner.ensure_session(session_key, backend=self.id)
        assert isinstance(live, _LiveAcpProcess)
        if live.active_turn is not None:
            return {"ok": False, "skipped": "busy", "backend": self.id, "conversation_id": conv_id}
        prev_live_usage = live.context_usage
        res = await self.ask(
            runner,
            session_key,
            "/compact",
            allow_steer=False,
            timeout_override=max(5.0, float(timeout)),
        )
        if res.cancelled or res.superseded:
            return {
                "ok": False,
                "skipped": "interrupted",
                "backend": self.id,
                "conversation_id": conv_id,
                "before": before,
            }
        if not res.ok:
            return {
                "ok": False,
                "error": res.error or res.status or "compact failed",
                "backend": self.id,
                "conversation_id": conv_id,
                "before": before,
            }
        self.on_after_compact(live, prev_live_usage)
        return None

    async def interrupt_live(self, live: Any) -> bool | None:
        if not (isinstance(live, _LiveAcpProcess) and live.alive and live.conversation_id):
            return None
        if live.active_turn is None:
            return False
        try:
            await live.notify("session/cancel", {"sessionId": live.conversation_id})
            return True
        except Exception as exc:
            logger.warning("ACP session/cancel failed (%s); falling back to terminate.", exc)
            return None
