from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from mochipaw.bridge.acp_process import (
    AcpTurnResult,
    StepCallback,
    TextCallback,
    _LiveAcpProcess,
    parse_acp_config_options,
    select_dsh_account_fallback_model,
)
from mochipaw.bridge.agy_transcript import (
    infer_agy_context_window,
    parse_agy_models_output,
    read_agy_transcript_context_usage,
    resolve_agy_binary,
    resolve_dsh_base_command,
    resolve_dsh_command,
)
from mochipaw.bridge.codex_app_server import (
    _LiveCodexAppServerProcess,
    resolve_codex_base_command,
    resolve_codex_binary,
)
from mochipaw.bridge.job_object import ProcessJobObject
from mochipaw.bridge.process_utils import (
    build_subprocess_env,
    detect_windows_system_proxy,
    parse_windows_proxy_server,
    windows_no_window_kwargs,
)
from mochipaw.bridge.providers import (
    BACKEND_DISPLAY_NAMES,
    DEFAULT_BACKEND,
    SUPPORTED_BACKENDS,
    AgentProvider,
    LiveProviderProcess,
    get_provider,
    match_model_value,
    normalize_backend_name,
    resolve_provider,
)
from mochipaw.config import AcpBridgeConfig, ExternalMCPServerConfig

logger = logging.getLogger(__name__)

__all__ = [
    "AcpRunner",
    "AcpTurnResult",
    "BACKEND_DISPLAY_NAMES",
    "SUPPORTED_BACKENDS",
    "StepCallback",
    "TextCallback",
    "build_subprocess_env",
    "detect_windows_system_proxy",
    "infer_agy_context_window",
    "parse_acp_config_options",
    "parse_agy_models_output",
    "parse_windows_proxy_server",
    "read_agy_transcript_context_usage",
    "resolve_agy_binary",
    "resolve_codex_base_command",
    "resolve_codex_binary",
    "resolve_dsh_base_command",
    "resolve_dsh_command",
    "select_dsh_account_fallback_model",
    "windows_no_window_kwargs",
]


class AcpRunner:
    """Manages session routing, persona isolation, per-session locks, and the warm CLI process pool.

    Backend-specific protocol details live inside `mochipaw.bridge.providers.*`.
    """

    def __init__(
        self,
        config: AcpBridgeConfig,
        command_override: list[str] | None = None,
        command_overrides_by_backend: dict[str, list[str]] | None = None,
        mcp_url: str = "",
        mcp_token: str = "",
        agy_brain_roots: list[Path] | None = None,
        extra_writable_roots: list[str] | None = None,
        extra_external_mcp_servers: dict[str, ExternalMCPServerConfig] | None = None,
    ) -> None:
        self.config = config
        self._command_override = list(command_override) if command_override else None
        self._command_overrides_by_backend: dict[str, list[str]] = (
            {
                str(k).strip().lower(): list(v)
                for k, v in command_overrides_by_backend.items()
                if str(k).strip() and v
            }
            if command_overrides_by_backend
            else {}
        )
        self._mcp_url = str(mcp_url or "").strip()
        self._mcp_token = str(mcp_token or "").strip()
        self._rules_text: str = ""
        self._remote_rules_text: str = ""
        self._extra_external_mcp_servers: dict[str, ExternalMCPServerConfig] = dict(extra_external_mcp_servers or {})
        self._agy_brain_roots: list[Path] | None = list(agy_brain_roots) if agy_brain_roots is not None else None
        self._extra_writable_roots: list[str] = [
            str(Path(r).expanduser().resolve()) for r in (extra_writable_roots or []) if str(r or "").strip()
        ]

        self._sessions_path = Path(config.sessions_file)
        self._conversations: dict[str, str] = {}
        self._prev_conversations: dict[str, list[str]] = {}
        self._models: dict[str, str] = {}
        self._efforts: dict[str, str] = {}
        self._backends: dict[str, str] = {}
        self._cached_models_by_backend: dict[str, list[tuple[str, str]]] = {}
        self._cached_models_ts_by_backend: dict[str, float] = {}
        self._cached_default_model_by_backend: dict[str, str] = {}
        self._cached_efforts_by_backend: dict[str, list[tuple[str, str]]] = {}
        self._cached_codex_efforts_by_model: dict[str, list[tuple[str, str]]] = {}
        self._processes: dict[str, LiveProviderProcess] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._busy_keys: set[str] = set()
        self._job: ProcessJobObject | None = None

        self._load_sessions()

    def set_mcp_endpoint(self, url: str, token: str = "") -> None:
        self._mcp_url = str(url or "").strip()
        self._mcp_token = str(token or "").strip()

    @property
    def rules_text(self) -> str:
        return self._rules_text

    def set_rules_text(self, text: str) -> None:
        self._rules_text = str(text or "").strip()

    @property
    def remote_rules_text(self) -> str:
        return self._remote_rules_text

    def set_remote_rules_text(self, text: str) -> None:
        self._remote_rules_text = str(text or "").strip()

    def effective_external_mcp_servers(self) -> dict[str, ExternalMCPServerConfig]:
        merged = dict(self.config.external_mcp_servers or {})
        for k, v in self._extra_external_mcp_servers.items():
            if k not in merged:
                merged[k] = v
        return merged

    @staticmethod
    def normalize_backend_name(raw: str) -> str:
        return normalize_backend_name(raw)

    @property
    def backend(self) -> str:
        val = (self.config.backend or DEFAULT_BACKEND).strip().lower()
        return val if val in SUPPORTED_BACKENDS else DEFAULT_BACKEND

    @property
    def backend_display_name(self) -> str:
        return resolve_provider(self.backend).display_name

    def effective_backend(self, session_key: str | None = None) -> str:
        if session_key:
            ov = (self._backends.get(session_key) or "").strip().lower()
            if ov in SUPPORTED_BACKENDS:
                return ov
        return self.backend

    def provider_for(self, session_key: str | None = None) -> AgentProvider:
        return resolve_provider(self.effective_backend(session_key))

    def get_backend_override(self, session_key: str) -> str:
        ov = (self._backends.get(session_key) or "").strip().lower()
        return ov if ov in SUPPORTED_BACKENDS else ""

    def backend_display_name_for(self, session_key: str | None = None) -> str:
        return self.provider_for(session_key).display_name

    def use_codex_for(self, session_key: str | None = None) -> bool:
        return self.provider_for(session_key).capabilities.uses_codex_protocol

    def supports_account_usage_for(self, session_key: str | None = None) -> bool:
        return self.provider_for(session_key).capabilities.supports_account_usage

    @property
    def requires_plugin_sync(self) -> bool:
        active_backends = {self.backend, *self._backends.values()}
        return any(resolve_provider(b).capabilities.requires_plugin_sync for b in active_backends)

    @property
    def supports_steering(self) -> bool:
        return resolve_provider(self.backend).capabilities.supports_steering

    def supports_steering_for(self, session_key: str | None = None) -> bool:
        return self.provider_for(session_key).capabilities.supports_steering

    @property
    def supports_usage_cli(self) -> bool:
        return resolve_provider(self.backend).capabilities.supports_usage_cli

    def supports_usage_cli_for(self, session_key: str | None = None) -> bool:
        return self.provider_for(session_key).capabilities.supports_usage_cli

    def _assign_child_to_job(self, pid: int | None) -> bool:
        if not pid:
            return False
        if self._job is None:
            self._job = ProcessJobObject()
        return self._job.assign_pid(pid)

    def _track_child_pid(self, pid: int | None, *, backend: str | None = None) -> None:
        eff = (backend or self.backend).strip().lower()
        if not pid or self._command_override is not None or eff in self._command_overrides_by_backend:
            return
        try:
            from mochipaw.bridge.lifecycle import record_managed_pid

            record_managed_pid(self._sessions_path.parent, pid, kind=eff)
        except Exception:
            pass

    def _untrack_child_pid(self, pid: int | None, *, backend: str | None = None) -> None:
        eff = (backend or self.backend).strip().lower()
        if not pid or self._command_override is not None or eff in self._command_overrides_by_backend:
            return
        try:
            from mochipaw.bridge.lifecycle import remove_managed_pid

            remove_managed_pid(self._sessions_path.parent, pid)
        except Exception:
            pass

    def _load_sessions(self) -> None:
        load_path = self._sessions_path
        if not load_path.is_file() and load_path.name != "agy_sessions.json":
            legacy_path = load_path.with_name("agy_sessions.json")
            if legacy_path.is_file():
                load_path = legacy_path
        if not load_path.is_file():
            return
        try:
            data = json.loads(load_path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                convs = data.get("conversations") if isinstance(data.get("conversations"), dict) else data
                for k, v in convs.items():
                    if isinstance(k, str) and isinstance(v, str) and v.strip():
                        self._conversations[k] = v.strip()
                if isinstance(data.get("previous_conversations"), dict):
                    for k, v in data["previous_conversations"].items():
                        if isinstance(k, str) and isinstance(v, list):
                            cleaned = [str(x).strip() for x in v if isinstance(x, str) and x.strip()][-3:]
                            if cleaned:
                                self._prev_conversations[k] = cleaned
                if isinstance(data.get("models"), dict):
                    for k, v in data["models"].items():
                        if isinstance(k, str) and isinstance(v, str) and v.strip():
                            self._models[k] = v.strip()
                if isinstance(data.get("efforts"), dict):
                    for k, v in data["efforts"].items():
                        if isinstance(k, str) and isinstance(v, str) and v.strip():
                            self._efforts[k] = v.strip()
                if isinstance(data.get("backends"), dict):
                    for k, v in data["backends"].items():
                        if isinstance(k, str) and isinstance(v, str):
                            bv = v.strip().lower()
                            if bv in SUPPORTED_BACKENDS:
                                self._backends[k] = bv
        except Exception as exc:
            logger.warning("Failed to load ACP sessions file %s: %s", load_path, exc)

    def _save_sessions(self) -> None:
        try:
            self._sessions_path.parent.mkdir(parents=True, exist_ok=True)
            self._sessions_path.write_text(
                json.dumps(
                    {
                        "conversations": self._conversations,
                        "previous_conversations": self._prev_conversations,
                        "models": self._models,
                        "efforts": self._efforts,
                        "backends": self._backends,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Failed to save ACP sessions file %s: %s", self._sessions_path, exc)

    def _lock_for(self, session_key: str) -> asyncio.Lock:
        lock = self._locks.get(session_key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_key] = lock
        return lock

    def is_busy(self, session_key: str) -> bool:
        if session_key in self._busy_keys:
            return True
        live = self._processes.get(session_key)
        return isinstance(live, (_LiveAcpProcess, _LiveCodexAppServerProcess)) and live.active_turn is not None

    def is_backend_busy(self, backend: str) -> bool:
        b = (backend or DEFAULT_BACKEND).strip().lower()
        for key in list(self._busy_keys):
            if self.effective_backend(key) == b:
                return True
        for live in self._processes.values():
            if (
                isinstance(live, (_LiveAcpProcess, _LiveCodexAppServerProcess))
                and live.backend == b
                and live.active_turn is not None
            ):
                return True
        return False

    def invalidate_backend_cache(self, backend: str) -> None:
        b = (backend or DEFAULT_BACKEND).strip().lower()
        self._cached_models_by_backend.pop(b, None)
        self._cached_models_ts_by_backend.pop(b, None)
        self._cached_default_model_by_backend.pop(b, None)
        self._cached_efforts_by_backend.pop(b, None)
        if b in SUPPORTED_BACKENDS:
            get_provider(b).invalidate_cache(self)

    async def _close_and_untrack(self, live: LiveProviderProcess, *, fallback_backend: str) -> None:
        pid = live.proc.pid
        old_b = getattr(live, "backend", fallback_backend)
        await live.close_gracefully(wait_timeout=3.0)
        self._untrack_child_pid(pid, backend=old_b)

    async def _recycle_process(self, session_key: str, *, fallback_backend: str) -> None:
        lock = self._lock_for(session_key)
        async with lock:
            live = self._processes.pop(session_key, None)
            if live is not None:
                await self._close_and_untrack(live, fallback_backend=fallback_backend)

    async def shutdown_backend(self, backend: str) -> list[str]:
        b = (backend or DEFAULT_BACKEND).strip().lower()
        affected: list[str] = []
        for key, live in list(self._processes.items()):
            live_b = getattr(live, "backend", self.effective_backend(key))
            if live_b != b:
                continue
            affected.append(key)
            lock = self._lock_for(key)
            async with lock:
                if self._processes.get(key) is live:
                    self._processes.pop(key, None)
                    await self._close_and_untrack(live, fallback_backend=b)
        return affected

    @staticmethod
    def _extract_persona_name(text: str, fallback: str) -> str:
        m_title = re.search(r"^\s*#\s*(?:全局)?角色设定[：:]\s*(.+?)\s*$", text, flags=re.MULTILINE)
        if m_title:
            return m_title.group(1).strip()
        m_id = re.search(r"【身份】[^\n]*?「([^」]+)」", text)
        if m_id:
            return m_id.group(1).strip()
        return fallback

    def _model_storage_key(self, session_key: str, backend: str | None = None) -> str:
        provider = resolve_provider(backend or self.effective_backend(session_key))
        return provider.format_storage_base_key(session_key)

    def _conv_storage_key(
        self,
        session_key: str,
        persona_key: str = "",
        backend: str | None = None,
    ) -> str:
        provider = resolve_provider(backend or self.effective_backend(session_key))
        return provider.format_conv_storage_key(session_key, persona_key)

    def resolve_persona(
        self,
        session_key: str | None = None,
        model_slug: str | None = None,
        backend: str | None = None,
    ) -> tuple[str, str, str]:
        """Resolve active `(persona_key, display_name, system_prompt_text)` for `session_key`."""
        personas = self.config.personas or {}
        if not personas:
            return "", "", ""

        provider = resolve_provider(backend or self.effective_backend(session_key))
        slug = (model_slug if model_slug is not None else self.effective_model(session_key)).strip().lower()
        fallback_candidates = provider.persona_fallback_keys
        matched_key = ""

        if slug:
            if slug in personas:
                matched_key = slug
            else:
                candidates = [k for k in personas.keys() if k != "default" and (slug.startswith(k) or k in slug)]
                if candidates:
                    matched_key = max(candidates, key=len)
                else:
                    matched_key = next((cand for cand in fallback_candidates if cand in personas), "")
        else:
            matched_key = next((cand for cand in fallback_candidates if cand in personas), "")

        if not matched_key:
            return "", "", ""

        raw_path = str(personas.get(matched_key) or "").strip()
        if not raw_path:
            return "", "", ""

        p = Path(raw_path)
        if not p.is_absolute():
            workdir_base = Path(self.config.workdir).resolve() if self.config.workdir else Path.cwd().resolve()
            cand = workdir_base / p
            p = cand if cand.is_file() else p
        if not p.is_file():
            logger.warning("Configured persona file for '%s' not found: %s", matched_key, p)
            return matched_key, matched_key, ""

        try:
            body = p.read_text(encoding="utf-8-sig").strip()
        except Exception as exc:
            logger.warning("Failed to read persona file %s: %s", p, exc)
            return matched_key, matched_key, ""

        if not body:
            return matched_key, matched_key, ""

        common_body = ""
        raw_common = str(getattr(self.config, "persona_common", "") or "").strip()
        if raw_common:
            cp = Path(raw_common)
            if not cp.is_absolute():
                workdir_base = Path(self.config.workdir).resolve() if self.config.workdir else Path.cwd().resolve()
                cand_w = workdir_base / cp
                cand_sib = p.parent / cp
                if cand_w.is_file():
                    cp = cand_w
                elif cand_sib.is_file():
                    cp = cand_sib
            if cp.is_file():
                try:
                    common_body = cp.read_text(encoding="utf-8-sig").strip()
                except Exception as exc:
                    logger.warning("Failed to read common persona file %s: %s", cp, exc)
            else:
                logger.warning("Configured common persona file not found: %s", cp)

        display = self._extract_persona_name(body, matched_key)
        combined = f"{body}\n\n{common_body}" if common_body else body
        prompt_text = (
            "【当前激活角色设定（最高优先级，请严格以此角色身份与语言风格回复，不要混用其他角色设定或口癖）】\n"
            f"{combined}"
        )
        return matched_key, display, prompt_text

    def active_persona_label(self, session_key: str) -> str:
        pkey, disp, _ = self.resolve_persona(session_key)
        if not pkey:
            return ""
        return f"{disp} ({pkey})" if disp and disp != pkey else pkey

    def get_conversation_id(self, session_key: str) -> str | None:
        pkey, _, _ = self.resolve_persona(session_key)
        return self._conversations.get(self._conv_storage_key(session_key, pkey))

    def known_session_keys(self) -> list[str]:
        keys: list[str] = []
        for raw_k in list(self._conversations.keys()) + list(self._models.keys()) + list(self._backends.keys()):
            base_k = raw_k.split("::persona:", 1)[0].split("::backend:", 1)[0]
            if base_k and base_k not in keys:
                keys.append(base_k)
        return keys

    def get_model_override(self, session_key: str) -> str:
        return self._models.get(self._model_storage_key(session_key), "")

    def get_effort_override(self, session_key: str) -> str:
        return self._efforts.get(self._model_storage_key(session_key), "")

    def effective_model(self, session_key: str | None = None) -> str:
        if session_key:
            ov = self._models.get(self._model_storage_key(session_key))
            if ov:
                return ov
        if self.effective_backend(session_key) != self.backend:
            return ""
        return self.config.model.strip()

    def effective_effort(self, session_key: str | None = None) -> str:
        if session_key:
            ov = self._efforts.get(self._model_storage_key(session_key))
            if ov:
                return ov
        if self.effective_backend(session_key) != self.backend:
            return ""
        return self.config.effort.strip()

    def get_context_usage(self, session_key: str) -> tuple[int, int] | None:
        live = self._processes.get(session_key)
        if isinstance(live, (_LiveAcpProcess, _LiveCodexAppServerProcess)) and live.alive and live.context_usage:
            return live.context_usage
        return self.provider_for(session_key).read_fallback_context_usage(self, session_key, live)

    def available_efforts(self, session_key: str | None = None) -> list[tuple[str, str]]:
        return self.provider_for(session_key).available_efforts(self, session_key)

    def is_process_warm(self, session_key: str) -> bool:
        live = self._processes.get(session_key)
        return bool(live and live.alive)

    def _base_cli_cmd(self, backend: str = DEFAULT_BACKEND) -> list[str]:
        b = (backend or DEFAULT_BACKEND).strip().lower()
        if b in self._command_overrides_by_backend:
            return list(self._command_overrides_by_backend[b])
        if self._command_override is not None:
            return list(self._command_override)
        return resolve_provider(b).resolve_base_command(self.config)

    @staticmethod
    def _match_model_value(target: str, available_models: list[tuple[str, str]]) -> str:
        return match_model_value(target, available_models)

    async def run_cli_oneshot(
        self,
        args: list[str],
        timeout: float = 30.0,
        *,
        backend: str | None = None,
    ) -> tuple[int, str, str]:
        """Run a standalone non-streaming CLI command (e.g. `models`, `-p /model`, `-p /usage`)."""
        eff_backend = (backend or DEFAULT_BACKEND).strip().lower()
        cmd = self._base_cli_cmd(eff_backend) + list(args)
        cwd = str(Path(self.config.workdir).resolve()) if self.config.workdir else None
        env = build_subprocess_env(proxy_url=self.config.proxy_url)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            **windows_no_window_kwargs(),
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            raise TimeoutError(f"{eff_backend} {' '.join(args)} timed out after {timeout:.0f}s")
        return (
            int(proc.returncode or 0),
            stdout_b.decode("utf-8", errors="replace").strip(),
            stderr_b.decode("utf-8", errors="replace").strip(),
        )

    async def list_models(
        self,
        *,
        session_key: str | None = None,
        force_refresh: bool = False,
    ) -> list[tuple[str, str]]:
        provider = self.provider_for(session_key)
        now = time.monotonic()
        cached_models = self._cached_models_by_backend.get(provider.id) or []
        cached_ts = self._cached_models_ts_by_backend.get(provider.id, 0.0)
        if not force_refresh and cached_models and (now - cached_ts) < 300.0:
            return list(cached_models)
        return await provider.list_models(self, session_key=session_key, force_refresh=force_refresh, now=now)

    async def get_default_model(self, *, session_key: str | None = None) -> tuple[str, str]:
        return await self.provider_for(session_key).get_default_model(self, session_key=session_key)

    async def get_account_usage(self, session_key: str | None = None) -> dict[str, Any]:
        return await self.provider_for(session_key).get_account_usage(self, session_key)

    async def get_codex_account_usage(self, session_key: str | None = None) -> dict[str, Any]:
        return await get_provider("codex").get_account_usage(self, session_key)

    async def ensure_session(self, session_key: str, *, backend: str | None = None) -> LiveProviderProcess:
        provider = resolve_provider(backend or self.effective_backend(session_key))
        expected_persona, _, _ = self.resolve_persona(session_key, backend=provider.id)
        existing = self._processes.get(session_key)
        if provider.matches_live(existing, expected_persona):
            assert existing is not None
            return existing

        lock = self._lock_for(session_key)
        async with lock:
            provider = resolve_provider(backend or self.effective_backend(session_key))
            expected_persona, _, _ = self.resolve_persona(session_key, backend=provider.id)
            existing = self._processes.get(session_key)
            if provider.matches_live(existing, expected_persona):
                assert existing is not None
                return existing
            if existing is not None:
                self._processes.pop(session_key, None)
                await self._close_and_untrack(existing, fallback_backend=provider.id)
            live = await provider.spawn_and_init(self, session_key)
            self._processes[session_key] = live
            return live

    async def prewarm(self, session_key: str) -> bool:
        """Eagerly spawn a warm subprocess for `session_key` so the first message avoids cold-start."""
        provider = self.provider_for(session_key)
        expected_persona, _, _ = self.resolve_persona(session_key, backend=provider.id)
        if provider.matches_live(self._processes.get(session_key), expected_persona):
            return False
        await self.ensure_session(session_key, backend=provider.id)
        logger.info("Pre-warmed %s session for session=%s.", provider.prewarm_log_label, session_key)
        return True

    def check_backend_available(self, backend: str) -> tuple[bool, str]:
        b = (backend or DEFAULT_BACKEND).strip().lower()
        if b not in SUPPORTED_BACKENDS:
            return False, f"不支持的后端 '{backend}'"
        if b in self._command_overrides_by_backend or self._command_override is not None:
            return True, "override"
        return get_provider(b).check_available(self.config)

    async def set_backend(
        self,
        session_key: str,
        backend: str,
        *,
        prewarm_now: bool | None = None,
    ) -> dict[str, Any]:
        """Hot-switch active agent backend (or `''`/`'default'`) for `session_key`."""
        norm = self.normalize_backend_name(backend)
        old_override = self._backends.get(session_key, "")
        old_backend = self.effective_backend(session_key)
        target_backend = norm or self.backend

        ok, detail = self.check_backend_available(target_backend)
        if not ok:
            raise FileNotFoundError(detail)

        if norm:
            self._backends[session_key] = norm
        else:
            self._backends.pop(session_key, None)

        changed = old_backend != target_backend
        if changed:
            await self._recycle_process(session_key, fallback_backend=old_backend)
            self._save_sessions()

            should_prewarm = (
                (self.config.prewarm_on_startup and int(self.config.idle_timeout_seconds) < 0)
                if prewarm_now is None
                else bool(prewarm_now)
            )
            if should_prewarm:
                try:
                    await self.prewarm(session_key)
                except Exception as exc:
                    if old_override:
                        self._backends[session_key] = old_override
                    else:
                        self._backends.pop(session_key, None)
                    self._save_sessions()
                    old_disp = BACKEND_DISPLAY_NAMES.get(old_backend, old_backend.upper())
                    new_disp = BACKEND_DISPLAY_NAMES.get(target_backend, target_backend.upper())
                    raise RuntimeError(f"切换到 {new_disp} 失败（已自动保留原后端 {old_disp}）：{exc}") from exc
        elif old_override != norm:
            self._save_sessions()

        return {
            "changed": changed,
            "old_backend": old_backend,
            "new_backend": target_backend,
            "warm": self.is_process_warm(session_key),
            "model": self.effective_model(session_key),
            "persona": self.active_persona_label(session_key),
            "conversation_id": self.get_conversation_id(session_key) or "",
        }

    def _maybe_schedule_prewarm(self, session_key: str, backend_id: str) -> None:
        if self.config.prewarm_on_startup and int(self.config.idle_timeout_seconds) < 0:
            asyncio.create_task(self._safe_prewarm(session_key), name=f"{backend_id}:prewarm:{session_key[:8]}")

    async def set_model(self, session_key: str, model_slug: str) -> bool:
        """Update model override for `session_key`, hot-switching when persona stays unchanged."""
        provider = self.provider_for(session_key)
        old_persona, _, _ = self.resolve_persona(session_key)
        slug = model_slug.strip()
        mkey = self._model_storage_key(session_key)
        if slug:
            self._models[mkey] = slug
        else:
            self._models.pop(mkey, None)
        self._save_sessions()
        new_persona, _, _ = self.resolve_persona(session_key)
        persona_changed = old_persona != new_persona

        if not persona_changed:
            if await provider.apply_model_hot(self, self._processes.get(session_key), slug, session_key):
                return False

        await self._recycle_process(session_key, fallback_backend=provider.id)
        self._maybe_schedule_prewarm(session_key, provider.id)
        return persona_changed

    async def set_effort(self, session_key: str, effort: str) -> None:
        """Update reasoning effort override for `session_key` (hot-switched in-place when warm)."""
        provider = self.provider_for(session_key)
        val = effort.strip().lower()
        ekey = self._model_storage_key(session_key)
        if val:
            self._efforts[ekey] = val
        else:
            self._efforts.pop(ekey, None)
        self._save_sessions()

        if await provider.apply_effort_hot(self, self._processes.get(session_key), val, session_key):
            return

        await self._recycle_process(session_key, fallback_backend=provider.id)
        self._maybe_schedule_prewarm(session_key, provider.id)

    async def _safe_prewarm(self, session_key: str) -> None:
        try:
            await self.prewarm(session_key)
        except Exception as exc:
            logger.warning(
                "Background %s prewarm failed for %s: %s",
                self.backend_display_name_for(session_key),
                session_key,
                exc,
            )

    def _schedule_idle_close(self, session_key: str, live: LiveProviderProcess) -> None:
        live.cancel_idle_timer()
        timeout = int(self.config.idle_timeout_seconds)
        eff_b = getattr(live, "backend", self.effective_backend(session_key))
        if timeout < 0:
            return
        if timeout == 0:
            async def _immediate_close() -> None:
                if not self.is_busy(session_key) and self._processes.get(session_key) is live:
                    self._processes.pop(session_key, None)
                    await live.close_gracefully()

            live.idle_timer = asyncio.create_task(_immediate_close(), name=f"{eff_b}:close:{session_key[:8]}")
            return

        async def _idle_sleep() -> None:
            try:
                await asyncio.sleep(timeout)
                if not self.is_busy(session_key) and self._processes.get(session_key) is live:
                    logger.info("Closing idle %s subprocess for session=%s after %ds.", eff_b, session_key, timeout)
                    self._processes.pop(session_key, None)
                    await live.close_gracefully()
            except asyncio.CancelledError:
                pass

        live.idle_timer = asyncio.create_task(_idle_sleep(), name=f"{eff_b}:idle:{session_key[:8]}")

    async def ask(
        self,
        session_key: str,
        prompt: str,
        *,
        allow_steer: bool = True,
        on_step: StepCallback | None = None,
        on_text: TextCallback | None = None,
        timeout_override: float | None = None,
        cancel_grace_seconds: float = 3.0,
    ) -> AcpTurnResult:
        return await self.provider_for(session_key).ask(
            self,
            session_key,
            prompt,
            allow_steer=allow_steer,
            on_step=on_step,
            on_text=on_text,
            timeout_override=timeout_override,
            cancel_grace_seconds=cancel_grace_seconds,
        )

    async def _ask_acp(
        self,
        session_key: str,
        prompt: str,
        *,
        allow_steer: bool = True,
        on_step: StepCallback | None = None,
        on_text: TextCallback | None = None,
        timeout_override: float | None = None,
        cancel_grace_seconds: float = 3.0,
    ) -> AcpTurnResult:
        return await self.ask(
            session_key,
            prompt,
            allow_steer=allow_steer,
            on_step=on_step,
            on_text=on_text,
            timeout_override=timeout_override,
            cancel_grace_seconds=cancel_grace_seconds,
        )

    async def compact_session(self, session_key: str, *, timeout: float = 180.0) -> dict[str, Any]:
        """Compact the active conversation for `session_key` across registered backends."""
        provider = self.provider_for(session_key)
        if self.is_busy(session_key):
            return {"ok": False, "skipped": "busy", "backend": provider.id}

        conv_id = self.get_conversation_id(session_key) or ""
        if not conv_id:
            return {"ok": False, "skipped": "no_session", "backend": provider.id}

        before = self.get_context_usage(session_key)
        started = time.monotonic()
        early = await provider.compact(self, session_key, conv_id, before, timeout=timeout)
        if early is not None:
            return early

        after = self.get_context_usage(session_key)
        return {
            "ok": True,
            "backend": provider.id,
            "conversation_id": conv_id,
            "before": before,
            "after": after,
            "duration_seconds": time.monotonic() - started,
        }

    async def abort(self, session_key: str, *, force_kill: bool = False) -> bool:
        live = self._processes.get(session_key)
        if live is None:
            return False
        live_backend = getattr(live, "backend", self.effective_backend(session_key))
        if not force_kill:
            interrupted = await resolve_provider(live_backend).interrupt_live(live)
            if interrupted is not None:
                return interrupted

        self._processes.pop(session_key, None)
        pid = live.proc.pid
        await live.terminate()
        self._untrack_child_pid(pid, backend=live_backend)
        return True

    async def reset(self, session_key: str) -> bool:
        """Reset conversation for `session_key`, archiving previous ID so `/undo` can restore it.

        Returns True if an existing conversation was archived.
        """
        await self.abort(session_key, force_kill=True)
        eff_backend = self.effective_backend(session_key)
        pkey, _, _ = self.resolve_persona(session_key, backend=eff_backend)
        conv_key = self._conv_storage_key(session_key, pkey, backend=eff_backend)
        archived = False
        old_id = self._conversations.pop(conv_key, None)
        if old_id:
            stack = self._prev_conversations.setdefault(conv_key, [])
            if not stack or stack[-1] != old_id:
                stack.append(old_id)
            if len(stack) > 3:
                del stack[:-3]
            archived = True
            self._save_sessions()
        self._maybe_schedule_prewarm(session_key, eff_backend)
        return archived

    async def restore_previous_session(self, session_key: str) -> tuple[bool, str]:
        """Restore the most recently `/new`-reset conversation ID for `session_key`."""
        if self.is_busy(session_key):
            return False, "当前有正在进行的推理轮次，请等待完成或先发 /stop 后再撤回。"
        eff_backend = self.effective_backend(session_key)
        pkey, _, _ = self.resolve_persona(session_key, backend=eff_backend)
        conv_key = self._conv_storage_key(session_key, pkey, backend=eff_backend)
        stack = self._prev_conversations.get(conv_key) or []
        if not stack:
            return False, "没有可撤回的上一条对话记录。"
        prev_id = stack.pop()
        if not stack:
            self._prev_conversations.pop(conv_key, None)
        await self.abort(session_key, force_kill=True)
        self._conversations[conv_key] = prev_id
        self._save_sessions()
        self._maybe_schedule_prewarm(session_key, eff_backend)
        return True, prev_id

    async def shutdown(self) -> None:
        items = list(self._processes.items())
        self._processes.clear()
        for _, live in items:
            await self._close_and_untrack(live, fallback_backend=self.backend)
        if self._job is not None:
            self._job.close()
            self._job = None
