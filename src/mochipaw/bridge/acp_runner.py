from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import time
from pathlib import Path
from typing import Any

import yaml

from mochipaw.bridge.acp_process import (
    AcpTurnResult,
    StepCallback,
    TextCallback,
    _AcpTurnState,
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
    build_codex_app_server_command,
    build_codex_subprocess_env,
    resolve_codex_base_command,
    resolve_codex_binary,
)
from mochipaw.bridge.job_object import ProcessJobObject
from mochipaw.bridge.process_utils import (
    build_subprocess_env,
    detect_windows_system_proxy,
    parse_windows_proxy_server,
    wait_with_activity,
    windows_no_window_kwargs,
)
from mochipaw.config import AcpBridgeConfig

logger = logging.getLogger(__name__)

SUPPORTED_BACKENDS = ("agy", "dsh", "codex")
BACKEND_DISPLAY_NAMES = {
    "agy": "AGY",
    "dsh": "DSH",
    "codex": "Codex",
}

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
    """On-demand agent runner supporting Antigravity CLI (`agy`), DeepSeek Harness (`dsh`), and Codex App Server (`codex`)."""

    def __init__(
        self,
        config: AcpBridgeConfig,
        command_override: list[str] | None = None,
        *,
        mcp_url: str = "",
        mcp_token: str = "",
        command_overrides_by_backend: dict[str, list[str]] | None = None,
        agy_brain_roots: list[Path] | None = None,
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
        self._mcp_token = str(token) if (token := str(mcp_token or "").strip()) else ""
        self._agy_brain_roots: list[Path] | None = list(agy_brain_roots) if agy_brain_roots is not None else None

        self._sessions_path = Path(config.sessions_file)
        self._conversations: dict[str, str] = {}
        self._models: dict[str, str] = {}
        self._efforts: dict[str, str] = {}
        self._backends: dict[str, str] = {}
        self._cached_models_by_backend: dict[str, list[tuple[str, str]]] = {}
        self._cached_models_ts_by_backend: dict[str, float] = {}
        self._cached_default_model_by_backend: dict[str, str] = {}
        self._cached_efforts_by_backend: dict[str, list[tuple[str, str]]] = {}
        self._cached_codex_efforts_by_model: dict[str, list[tuple[str, str]]] = {}
        self._processes: dict[str, _LiveAcpProcess | _LiveCodexAppServerProcess] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._busy_keys: set[str] = set()
        self._job: ProcessJobObject | None = None

        self._load_sessions()

    def set_mcp_endpoint(self, url: str, token: str = "") -> None:
        self._mcp_url = str(url or "").strip()
        self._mcp_token = str(token or "").strip()

    @staticmethod
    def normalize_backend_name(raw: str) -> str:
        val = (raw or "").strip().lower()
        if val in ("", "default", "reset", "auto", "默认"):
            return ""
        if val in ("agy", "antigravity"):
            return "agy"
        if val in ("dsh", "deepseek", "deepseek-harness"):
            return "dsh"
        if val in ("codex", "openai", "openai-codex"):
            return "codex"
        raise ValueError(f"Unsupported agent backend: {raw!r}")

    @property
    def backend(self) -> str:
        val = (self.config.backend or "agy").strip().lower()
        return val if val in SUPPORTED_BACKENDS else "agy"

    @property
    def backend_display_name(self) -> str:
        return BACKEND_DISPLAY_NAMES.get(self.backend, "AGY")

    def effective_backend(self, session_key: str | None = None) -> str:
        if session_key:
            ov = (self._backends.get(session_key) or "").strip().lower()
            if ov in SUPPORTED_BACKENDS:
                return ov
        return self.backend

    def get_backend_override(self, session_key: str) -> str:
        ov = (self._backends.get(session_key) or "").strip().lower()
        return ov if ov in SUPPORTED_BACKENDS else ""

    def backend_display_name_for(self, session_key: str | None = None) -> str:
        return BACKEND_DISPLAY_NAMES.get(self.effective_backend(session_key), "AGY")

    def use_codex_for(self, session_key: str | None = None) -> bool:
        return self.effective_backend(session_key) == "codex"

    @property
    def supports_steering(self) -> bool:
        # dsh-acp strictly enforces one prompt per session at a time; AGY ACP and Codex App Server support mid-turn steering.
        return self.backend in ("agy", "codex")

    def supports_steering_for(self, session_key: str | None = None) -> bool:
        return self.effective_backend(session_key) in ("agy", "codex")

    @property
    def supports_usage_cli(self) -> bool:
        return self.backend == "agy"

    def supports_usage_cli_for(self, session_key: str | None = None) -> bool:
        return self.effective_backend(session_key) == "agy"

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
        b = (backend or "agy").strip().lower()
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
        b = (backend or "agy").strip().lower()
        self._cached_models_by_backend.pop(b, None)
        self._cached_models_ts_by_backend.pop(b, None)
        self._cached_default_model_by_backend.pop(b, None)
        self._cached_efforts_by_backend.pop(b, None)
        if b == "codex":
            self._cached_codex_efforts_by_model.clear()

    async def shutdown_backend(self, backend: str) -> list[str]:
        b = (backend or "agy").strip().lower()
        affected: list[str] = []
        for key, live in list(self._processes.items()):
            live_b = getattr(live, "backend", self.effective_backend(key))
            if live_b != b:
                continue
            affected.append(key)
            lock = self._lock_for(key)
            async with lock:
                cur = self._processes.get(key)
                if cur is live:
                    self._processes.pop(key, None)
                    pid = live.proc.pid
                    await live.close_gracefully(wait_timeout=3.0)
                    self._untrack_child_pid(pid, backend=b)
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
        b = (backend or self.effective_backend(session_key)).strip().lower()
        if b == "agy":
            return session_key
        return f"{session_key}::backend:{b}"

    def _conv_storage_key(
        self,
        session_key: str,
        persona_key: str = "",
        backend: str | None = None,
    ) -> str:
        b = (backend or self.effective_backend(session_key)).strip().lower()
        base = self._model_storage_key(session_key, backend=b)
        if b == "agy" and (not persona_key or persona_key in ("default", "gemini")):
            return base
        if not persona_key or persona_key == "default":
            return base
        return f"{base}::persona:{persona_key}"

    def resolve_persona(
        self,
        session_key: str | None = None,
        model_slug: str | None = None,
        backend: str | None = None,
    ) -> tuple[str, str, str]:
        """Resolve active (persona_key, display_name, system_prompt_text) for session_key's active model."""
        personas = self.config.personas or {}
        if not personas:
            return "", "", ""

        eff_backend = (backend or self.effective_backend(session_key)).strip().lower()
        slug = (model_slug if model_slug is not None else self.effective_model(session_key)).strip().lower()
        matched_key = ""
        if eff_backend == "codex":
            fallback_candidates = ("codex", "openai", "gpt", "default")
        elif eff_backend == "dsh":
            fallback_candidates = ("dsh", "deepseek", "default")
        else:
            fallback_candidates = ("default", "gemini")

        if slug:
            if slug in personas:
                matched_key = slug
            else:
                candidates = [k for k in personas.keys() if k != "default" and (slug.startswith(k) or k in slug)]
                if candidates:
                    matched_key = max(candidates, key=len)
                else:
                    for cand in fallback_candidates:
                        if cand in personas:
                            matched_key = cand
                            break
        else:
            for cand in fallback_candidates:
                if cand in personas:
                    matched_key = cand
                    break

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

        display = self._extract_persona_name(body, matched_key)
        prompt_text = (
            "【当前激活角色设定（最高优先级，请严格以此角色身份与语言风格回复，不要混用其他角色设定或口癖）】\n"
            f"{body}"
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
        if self.effective_backend(session_key) == "agy":
            cid = ""
            if isinstance(live, _LiveAcpProcess) and live.alive and live.conversation_id:
                cid = live.conversation_id
            if not cid:
                cid = self.get_conversation_id(session_key) or ""
            if cid:
                default_win = infer_agy_context_window(self.effective_model(session_key))
                return read_agy_transcript_context_usage(
                    cid,
                    brain_roots=self._agy_brain_roots,
                    default_window=default_win,
                )
        return None

    def available_efforts(self, session_key: str | None = None) -> list[tuple[str, str]]:
        eff_backend = self.effective_backend(session_key)
        if eff_backend == "codex":
            cur_model = self.effective_model(session_key)
            if session_key:
                live = self._processes.get(session_key)
                if isinstance(live, _LiveCodexAppServerProcess) and live.alive:
                    m = cur_model or live.current_model or live.default_model
                    if m and m in live.efforts_by_model and live.efforts_by_model[m]:
                        return list(live.efforts_by_model[m])
                    if live.available_efforts:
                        return list(live.available_efforts)
            m_lookup = cur_model or self._cached_default_model_by_backend.get("codex", "")
            if m_lookup and m_lookup in self._cached_codex_efforts_by_model:
                return list(self._cached_codex_efforts_by_model[m_lookup])
            cached = self._cached_efforts_by_backend.get("codex")
            if cached:
                return list(cached)
            return [("low", "low"), ("medium", "medium"), ("high", "high"), ("xhigh", "xhigh")]

        if session_key:
            live = self._processes.get(session_key)
            if (
                isinstance(live, _LiveAcpProcess)
                and live.alive
                and live.backend == eff_backend
                and live.available_efforts
            ):
                return list(live.available_efforts)
        cached = self._cached_efforts_by_backend.get(eff_backend)
        if cached:
            return list(cached)
        if eff_backend == "dsh":
            return [("off", "Off"), ("low", "Low"), ("high", "High"), ("max", "Max")]
        return [("low", "low"), ("medium", "medium"), ("high", "high"), ("xhigh", "xhigh"), ("max", "max")]

    def is_process_warm(self, session_key: str) -> bool:
        live = self._processes.get(session_key)
        return bool(live and live.alive)

    def _base_cli_cmd(self, backend: str = "agy") -> list[str]:
        b = (backend or "agy").strip().lower()
        if b in self._command_overrides_by_backend:
            return list(self._command_overrides_by_backend[b])
        if self._command_override is not None:
            return list(self._command_override)
        return [resolve_agy_binary(self.config.agy_bin)]

    def _write_dsh_persona_patch(self, persona_key: str, persona_prompt: str) -> str:
        safe_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", persona_key or "default").strip("_") or "default"
        patch_dir = self._sessions_path.parent if str(self._sessions_path.parent) else Path("data")
        patch_dir.mkdir(parents=True, exist_ok=True)
        patch_path = (patch_dir / f"dsh_persona_{safe_key}.yml").resolve()
        patch_data = [{"id": "system-prompt", "config": {"personaPrefix": persona_prompt}}]
        patch_text = yaml.safe_dump(patch_data, allow_unicode=True, sort_keys=False)
        if not patch_path.is_file() or patch_path.read_text(encoding="utf-8", errors="replace") != patch_text:
            patch_path.write_text(patch_text, encoding="utf-8")
        return str(patch_path)

    def _build_acp_command(
        self,
        *,
        backend: str | None = None,
        persona_key: str = "",
        persona_prompt: str = "",
    ) -> list[str]:
        eff_backend = (backend or self.backend).strip().lower()
        override = self._command_overrides_by_backend.get(eff_backend) or self._command_override
        if eff_backend == "dsh":
            extra_patches: list[str] = []
            if persona_prompt:
                try:
                    extra_patches.append(self._write_dsh_persona_patch(persona_key, persona_prompt))
                except Exception as exc:
                    logger.warning("Failed to write DSH persona patch file: %s", exc)
            raw_patch = (self.config.dsh_patch or "").strip()
            if raw_patch:
                p = Path(raw_patch)
                if not p.is_absolute():
                    base = Path(self.config.workdir).resolve() if self.config.workdir else Path.cwd().resolve()
                    p = (base / p).resolve()
                extra_patches.append(str(p))

            profile = (self.config.dsh_profile or "acp").strip() or "acp"
            if override is not None:
                cmd = [*override, "--profile", profile]
                for patch in extra_patches:
                    cmd.extend(["--patch", patch])
                return cmd
            return resolve_dsh_command(
                self.config.dsh_bin,
                profile=profile,
                extra_patches=extra_patches,
            )

        cmd = self._base_cli_cmd("agy")
        cmd.append("acp")
        if self.config.dangerously_skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        return cmd

    def _build_acp_mcp_servers(self, backend: str | None = None) -> list[dict[str, Any]]:
        eff_backend = (backend or self.backend).strip().lower()
        if eff_backend != "dsh" or not self._mcp_url:
            return []
        headers: list[dict[str, str]] = []
        if self._mcp_token:
            headers.append({"name": "Authorization", "value": f"Bearer {self._mcp_token}"})
        return [
            {
                "name": "mochipaw",
                "type": "http",
                "url": self._mcp_url,
                "headers": headers,
            }
        ]

    @staticmethod
    def _match_model_value(target: str, available_models: list[tuple[str, str]]) -> str:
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

    async def _apply_live_model(self, live: _LiveAcpProcess, model_val: str) -> None:
        resolved = self._match_model_value(model_val, live.available_models)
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
                self._cache_config_metadata(live)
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

    async def _apply_live_effort(self, live: _LiveAcpProcess, effort_val: str) -> None:
        cfg_id = live.effort_config_id or ("reasoning_effort" if live.backend == "dsh" else "thought_level")
        resp = await live.rpc(
            "session/set_config_option",
            {"sessionId": live.conversation_id, "configId": cfg_id, "value": effort_val},
            timeout=15.0,
        )
        if "error" in resp:
            raise RuntimeError(str(resp["error"]))
        res_body = resp.get("result") or {}
        if isinstance(res_body, dict) and "configOptions" in res_body:
            live.apply_config_options(res_body.get("configOptions"), update_models=(live.backend == "dsh"))
            self._cache_config_metadata(live)
        else:
            live.current_effort = effort_val

    def _cache_config_metadata(self, live: _LiveAcpProcess) -> None:
        b = (live.backend or self.backend).strip().lower()
        if live.available_models:
            self._cached_models_by_backend[b] = list(live.available_models)
            self._cached_models_ts_by_backend[b] = time.monotonic()
        if live.current_model and not self.get_model_override_any(live):
            self._cached_default_model_by_backend[b] = live.current_model
        elif live.current_model and not self._cached_default_model_by_backend.get(b):
            self._cached_default_model_by_backend[b] = live.current_model
        if live.available_efforts:
            self._cached_efforts_by_backend[b] = list(live.available_efforts)

    def get_model_override_any(self, live: _LiveAcpProcess) -> bool:
        if live.backend != self.backend:
            return False
        return bool(live.current_model and self.config.model.strip() == live.current_model)

    async def run_cli_oneshot(self, args: list[str], timeout: float = 30.0) -> tuple[int, str, str]:
        """Run a standalone non-streaming `agy` CLI command (e.g. `models`, `-p /model`, `-p /usage`)."""
        cmd = self._base_cli_cmd("agy") + list(args)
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
            raise TimeoutError(f"agy {' '.join(args)} timed out after {timeout:.0f}s")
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
        eff_backend = self.effective_backend(session_key)
        now = time.monotonic()
        cached_models = self._cached_models_by_backend.get(eff_backend) or []
        cached_ts = self._cached_models_ts_by_backend.get(eff_backend, 0.0)
        if not force_refresh and cached_models and (now - cached_ts) < 300.0:
            return list(cached_models)

        if session_key:
            live = self._processes.get(session_key)
            if (
                isinstance(live, _LiveAcpProcess)
                and live.alive
                and live.backend == eff_backend
                and live.available_models
                and not force_refresh
            ):
                self._cached_models_by_backend[eff_backend] = list(live.available_models)
                self._cached_models_ts_by_backend[eff_backend] = now
                return list(live.available_models)

        if eff_backend == "codex":
            target_key = session_key or next(
                (
                    k
                    for k, p in self._processes.items()
                    if isinstance(p, _LiveCodexAppServerProcess) and p.backend == "codex"
                ),
                "__probe__",
            )
            if not force_refresh and target_key in self._processes:
                live = self._processes.get(target_key)
                if isinstance(live, _LiveCodexAppServerProcess) and live.alive and live.available_models:
                    self._cached_models_by_backend["codex"] = list(live.available_models)
                    self._cached_models_ts_by_backend["codex"] = now
                    return list(live.available_models)
            live = await self._ensure_codex_session(target_key)
            if force_refresh or not live.available_models:
                models, efforts_by_model, def_model = await live.fetch_models()
                self._cache_codex_metadata(live, models=models, efforts_by_model=efforts_by_model, default_model=def_model)
            return list(live.available_models or self._cached_models_by_backend.get("codex") or [])

        if eff_backend == "dsh":
            target_key = session_key or next(
                (k for k, p in self._processes.items() if isinstance(p, _LiveAcpProcess) and p.backend == "dsh"),
                "__probe__",
            )
            if force_refresh and target_key in self._processes:
                live = self._processes.get(target_key)
                if isinstance(live, _LiveAcpProcess) and live.alive and live.backend == "dsh" and live.available_models:
                    self._cached_models_by_backend["dsh"] = list(live.available_models)
                    self._cached_models_ts_by_backend["dsh"] = now
                    return list(live.available_models)
            live = await self._ensure_acp_session(target_key)
            if live.available_models:
                self._cached_models_by_backend["dsh"] = list(live.available_models)
                self._cached_models_ts_by_backend["dsh"] = now
                return list(live.available_models)
            return list(self._cached_models_by_backend.get("dsh") or [])

        rc, out, err = await self.run_cli_oneshot(["models"], timeout=30.0)
        models = parse_agy_models_output(out)
        if not models and rc != 0:
            raise RuntimeError(err or out or f"agy models exited with code {rc}")
        if models:
            self._cached_models_by_backend["agy"] = models
            self._cached_models_ts_by_backend["agy"] = now
        return list(models)

    async def get_default_model(self, *, session_key: str | None = None) -> tuple[str, str]:
        eff_backend = self.effective_backend(session_key)
        if eff_backend == "codex":
            slug = self._cached_default_model_by_backend.get("codex", "")
            models = list(self._cached_models_by_backend.get("codex") or [])
            if session_key:
                live = self._processes.get(session_key)
                if isinstance(live, _LiveCodexAppServerProcess) and live.alive:
                    slug = live.default_model or live.current_model or slug
                    if live.available_models:
                        models = list(live.available_models)
            if not slug:
                live = await self._ensure_codex_session(session_key or "__probe__")
                slug = live.default_model or live.current_model
                if live.available_models:
                    models = list(live.available_models)
            if not slug:
                return "", ""
            disp = next((d for s, d in models if s == slug), slug)
            return slug, disp

        if eff_backend == "dsh":
            slug = self._cached_default_model_by_backend.get("dsh", "")
            models = list(self._cached_models_by_backend.get("dsh") or [])
            if session_key:
                live = self._processes.get(session_key)
                if isinstance(live, _LiveAcpProcess) and live.alive and live.backend == "dsh":
                    slug = live.current_model or slug
                    if live.available_models:
                        models = list(live.available_models)
            if not slug:
                return "", ""
            disp = next((d for s, d in models if s == slug), slug)
            return slug, disp

        rc, out, _ = await self.run_cli_oneshot(["-p", "/model"], timeout=25.0)
        if rc == 0 and out:
            parsed = parse_agy_models_output(out)
            if parsed:
                return parsed[0]
        return "", ""

    def _load_mochipaw_rules_text(self) -> str:
        candidates: list[Path] = []
        if self.config.workdir:
            candidates.append(
                Path(self.config.workdir).resolve() / "integrations" / "agy-plugin" / "mochipaw" / "rules" / "AGENTS.md"
            )
        candidates.append(
            Path(__file__).resolve().parents[3] / "integrations" / "agy-plugin" / "mochipaw" / "rules" / "AGENTS.md"
        )
        for cand in candidates:
            if cand.is_file():
                try:
                    return cand.read_text(encoding="utf-8-sig").strip()
                except Exception as exc:
                    logger.debug("Failed to read MochiPaw rules %s: %s", cand, exc)
        return ""

    def _build_codex_developer_instructions(self, persona_prompt: str) -> str:
        parts = [p.strip() for p in (self._load_mochipaw_rules_text(), persona_prompt) if p and p.strip()]
        return "\n\n".join(parts)

    def _cache_codex_metadata(
        self,
        live: _LiveCodexAppServerProcess,
        *,
        models: list[tuple[str, str]] | None = None,
        efforts_by_model: dict[str, list[tuple[str, str]]] | None = None,
        default_model: str = "",
    ) -> None:
        m_list = list(models if models is not None else live.available_models)
        if m_list:
            self._cached_models_by_backend["codex"] = m_list
            self._cached_models_ts_by_backend["codex"] = time.monotonic()
        e_map = efforts_by_model if efforts_by_model is not None else live.efforts_by_model
        for mid, effs in e_map.items():
            if effs:
                self._cached_codex_efforts_by_model[mid] = list(effs)
        d_model = default_model or live.default_model
        if d_model:
            self._cached_default_model_by_backend["codex"] = d_model
        target_m = live.current_model or d_model or (m_list[0][0] if m_list else "")
        if target_m and target_m in self._cached_codex_efforts_by_model:
            self._cached_efforts_by_backend["codex"] = list(self._cached_codex_efforts_by_model[target_m])

    async def _spawn_and_init_codex(self, session_key: str) -> _LiveCodexAppServerProcess:
        persona_key, persona_disp, persona_prompt = self.resolve_persona(session_key, backend="codex")
        override = self._command_overrides_by_backend.get("codex") or self._command_override
        base_cmd = list(override) if override is not None else resolve_codex_base_command(self.config.codex_bin)
        cmd = build_codex_app_server_command(
            base_cmd,
            mcp_url=self._mcp_url,
            mcp_token=self._mcp_token,
            approval_policy=self.config.codex_approval_policy,
        )
        cwd = str(Path(self.config.workdir).resolve()) if self.config.workdir else str(Path.cwd().resolve())
        env = build_codex_subprocess_env(proxy_url=self.config.proxy_url, mcp_token=self._mcp_token)

        logger.info(
            "Spawning Codex App Server subprocess: %s (cwd=%s, HTTPS_PROXY=%s)",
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
        self._assign_child_to_job(proc.pid)
        self._track_child_pid(proc.pid, backend="codex")
        live = _LiveCodexAppServerProcess(
            proc=proc,
            auto_approve_all=bool(self.config.dangerously_skip_permissions),
        )
        try:
            await live.initialize()
            try:
                models, efforts_by_model, def_model = await live.fetch_models()
                self._cache_codex_metadata(
                    live,
                    models=models,
                    efforts_by_model=efforts_by_model,
                    default_model=def_model,
                )
            except Exception as exc:
                logger.warning("Codex model/list during init failed: %s", exc)

            conv_key = self._conv_storage_key(session_key, persona_key, backend="codex")
            saved_cid = self._conversations.get(conv_key, "")
            model_val = self.effective_model(session_key)
            if model_val and live.available_models:
                model_val = self._match_model_value(model_val, live.available_models)
            sandbox_mode = (
                "danger-full-access"
                if self.config.dangerously_skip_permissions
                else (self.config.codex_sandbox or "workspace-write")
            )
            dev_inst = self._build_codex_developer_instructions(persona_prompt)
            tid = await live.start_or_resume_thread(
                cwd=cwd,
                saved_thread_id=saved_cid,
                model=model_val,
                approval_policy=self.config.codex_approval_policy,
                sandbox_mode=sandbox_mode,
                developer_instructions=dev_inst,
            )
            live.persona_key = persona_key
            live.current_model = model_val or live.default_model
            live.current_effort = self.effective_effort(session_key)
            if live.current_model and live.current_model in live.efforts_by_model:
                live.available_efforts = list(live.efforts_by_model[live.current_model])
            if persona_key:
                logger.info(
                    "Initialized Codex thread %s with persona=%s (%s).",
                    tid[:12],
                    persona_disp,
                    persona_key,
                )
            if self._conversations.get(conv_key) != tid:
                self._conversations[conv_key] = tid
                self._save_sessions()
            return live
        except Exception:
            pid = live.proc.pid
            await live.terminate()
            self._untrack_child_pid(pid, backend="codex")
            raise

    async def _ensure_codex_session(self, session_key: str) -> _LiveCodexAppServerProcess:
        expected_persona, _, _ = self.resolve_persona(session_key, backend="codex")
        existing = self._processes.get(session_key)
        if (
            isinstance(existing, _LiveCodexAppServerProcess)
            and existing.alive
            and existing.conversation_id
            and existing.persona_key == expected_persona
        ):
            return existing

        lock = self._lock_for(session_key)
        async with lock:
            expected_persona, _, _ = self.resolve_persona(session_key, backend="codex")
            existing = self._processes.get(session_key)
            if (
                isinstance(existing, _LiveCodexAppServerProcess)
                and existing.alive
                and existing.conversation_id
                and existing.persona_key == expected_persona
            ):
                return existing
            if existing is not None:
                self._processes.pop(session_key, None)
                pid = existing.proc.pid
                old_b = getattr(existing, "backend", "codex")
                await existing.close_gracefully(wait_timeout=3.0)
                self._untrack_child_pid(pid, backend=old_b)
            live = await self._spawn_and_init_codex(session_key)
            self._processes[session_key] = live
            return live

    async def get_codex_account_usage(self, session_key: str | None = None) -> dict[str, Any]:
        live = await self._ensure_codex_session(session_key or "__probe__")
        return await live.fetch_account_usage()

    async def _spawn_and_init_acp(self, session_key: str) -> _LiveAcpProcess:
        eff_backend = self.effective_backend(session_key)
        eff_disp = self.backend_display_name_for(session_key)
        persona_key, persona_disp, persona_prompt = self.resolve_persona(session_key, backend=eff_backend)
        cmd = self._build_acp_command(backend=eff_backend, persona_key=persona_key, persona_prompt=persona_prompt)
        cwd = str(Path(self.config.workdir).resolve()) if self.config.workdir else str(Path.cwd().resolve())
        env = build_subprocess_env(proxy_url=self.config.proxy_url)

        logger.info(
            "Spawning %s ACP subprocess: %s (cwd=%s, HTTPS_PROXY=%s)",
            eff_disp,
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
        self._assign_child_to_job(proc.pid)
        self._track_child_pid(proc.pid, backend=eff_backend)
        live = _LiveAcpProcess(proc=proc, backend=eff_backend)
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

            conv_key = self._conv_storage_key(session_key, persona_key, backend=eff_backend)
            mcp_servers = self._build_acp_mcp_servers(backend=eff_backend)
            meta_arg = (
                {"antigravity": {"systemPrompt": {"append": persona_prompt}}}
                if (eff_backend == "agy" and persona_prompt)
                else None
            )

            saved_cid = self._conversations.get(conv_key)
            sess_resp: dict[str, Any] | None = None
            if saved_cid:
                resume_params: dict[str, Any] = {"sessionId": saved_cid, "cwd": cwd, "mcpServers": mcp_servers}
                if meta_arg is not None:
                    resume_params["_meta"] = meta_arg
                res_try = await live.rpc(
                    "session/resume",
                    resume_params,
                    timeout=45.0,
                )
                if "error" not in res_try and isinstance(res_try.get("result"), dict):
                    sess_resp = res_try
                else:
                    logger.warning(
                        "ACP session/resume failed for %s (%s); creating a fresh session.",
                        conv_key,
                        res_try.get("error"),
                    )
                    self._conversations.pop(conv_key, None)
                    self._save_sessions()

            if sess_resp is None:
                new_params: dict[str, Any] = {"cwd": cwd, "mcpServers": mcp_servers}
                if meta_arg is not None:
                    new_params["_meta"] = meta_arg
                sess_resp = await live.rpc(
                    "session/new",
                    new_params,
                    timeout=45.0,
                )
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
                    eff_disp,
                    sid[:12],
                    persona_disp,
                    persona_key,
                )
            if self._conversations.get(conv_key) != sid:
                self._conversations[conv_key] = sid
                self._save_sessions()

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
                    update_models=(eff_backend == "dsh" or not live.available_models),
                )
                if eff_backend == "dsh" and live.current_model:
                    self._cached_default_model_by_backend["dsh"] = live.current_model

            self._cache_config_metadata(live)

            mode_val = (self.config.mode or "").strip()
            if eff_backend == "agy" and mode_val and not self.config.dangerously_skip_permissions:
                try:
                    await live.rpc("session/set_mode", {"sessionId": sid, "modeId": mode_val}, timeout=10.0)
                except Exception as exc:
                    logger.debug("ACP session/set_mode(%s) failed: %s", mode_val, exc)

            model_val = self.effective_model(session_key)
            if model_val:
                try:
                    await self._apply_live_model(live, model_val)
                except Exception as exc:
                    logger.warning("ACP model select(%s) failed: %s", model_val, exc)
            elif eff_backend == "dsh":
                auto_model = select_dsh_account_fallback_model(live.available_models, live.current_model, env)
                if auto_model:
                    try:
                        await self._apply_live_model(live, auto_model)
                        self._cached_default_model_by_backend["dsh"] = live.current_model or auto_model
                        logger.info(
                            "Auto-switched DSH ACP default from deepseek-official to logged-in account model: %s",
                            live.current_model or auto_model,
                        )
                    except Exception as exc:
                        logger.warning("Auto-switching DSH ACP to deepseek-account model (%s) failed: %s", auto_model, exc)

            effort_val = self.effective_effort(session_key)
            if effort_val:
                try:
                    await self._apply_live_effort(live, effort_val)
                except Exception as exc:
                    logger.warning("ACP effort select(%s) failed: %s", effort_val, exc)

            return live
        except Exception:
            pid = live.proc.pid
            await live.terminate()
            self._untrack_child_pid(pid, backend=eff_backend)
            raise

    async def _ensure_acp_session(self, session_key: str) -> _LiveAcpProcess:
        expected_backend = self.effective_backend(session_key)
        expected_persona, _, _ = self.resolve_persona(session_key, backend=expected_backend)
        existing = self._processes.get(session_key)
        if (
            isinstance(existing, _LiveAcpProcess)
            and existing.alive
            and existing.conversation_id
            and existing.backend == expected_backend
            and existing.persona_key == expected_persona
        ):
            return existing

        lock = self._lock_for(session_key)
        async with lock:
            expected_backend = self.effective_backend(session_key)
            expected_persona, _, _ = self.resolve_persona(session_key, backend=expected_backend)
            existing = self._processes.get(session_key)
            if (
                isinstance(existing, _LiveAcpProcess)
                and existing.alive
                and existing.conversation_id
                and existing.backend == expected_backend
                and existing.persona_key == expected_persona
            ):
                return existing
            if existing is not None:
                self._processes.pop(session_key, None)
                pid = existing.proc.pid
                old_b = getattr(existing, "backend", expected_backend)
                await existing.close_gracefully(wait_timeout=3.0)
                self._untrack_child_pid(pid, backend=old_b)
            live = await self._spawn_and_init_acp(session_key)
            self._processes[session_key] = live
            return live

    async def prewarm(self, session_key: str) -> bool:
        """Eagerly spawn a warm subprocess for session_key so the first user message avoids cold-start."""
        eff_backend = self.effective_backend(session_key)
        eff_disp = self.backend_display_name_for(session_key)
        if eff_backend == "codex":
            expected_persona, _, _ = self.resolve_persona(session_key, backend="codex")
            existing = self._processes.get(session_key)
            if (
                isinstance(existing, _LiveCodexAppServerProcess)
                and existing.alive
                and existing.conversation_id
                and existing.persona_key == expected_persona
            ):
                return False
            await self._ensure_codex_session(session_key)
            logger.info("Pre-warmed Codex App Server session for session=%s.", session_key)
            return True

        expected_persona, _, _ = self.resolve_persona(session_key, backend=eff_backend)
        existing = self._processes.get(session_key)
        if (
            isinstance(existing, _LiveAcpProcess)
            and existing.alive
            and existing.conversation_id
            and existing.backend == eff_backend
            and existing.persona_key == expected_persona
        ):
            return False
        await self._ensure_acp_session(session_key)
        logger.info("Pre-warmed %s ACP session for session=%s.", eff_disp, session_key)
        return True

    def check_backend_available(self, backend: str) -> tuple[bool, str]:
        b = (backend or "agy").strip().lower()
        if b not in SUPPORTED_BACKENDS:
            return False, f"不支持的后端 '{backend}'"
        if b in self._command_overrides_by_backend or self._command_override is not None:
            return True, "override"
        if b == "agy":
            exe = resolve_agy_binary(self.config.agy_bin)
            ok = bool(exe and (Path(exe).is_file() or shutil.which(exe) is not None))
            if ok:
                return True, exe
            return (
                False,
                f"未检测到官方 AGY CLI（{self.config.agy_bin}），请先安装并登录 agy，或在 config.yaml 中配置 acp_bridge.agy_bin。",
            )
        if b == "codex":
            argv = resolve_codex_base_command(self.config.codex_bin)
            if not argv:
                return False, "未检测到官方 Codex CLI。"
            head = argv[0]
            head_ok = Path(head).is_file() or shutil.which(head) is not None
            if head_ok and Path(head).name.lower() == "cmd.exe" and len(argv) >= 3:
                target = argv[2]
                head_ok = Path(target).is_file() or shutil.which(target) is not None
            if head_ok:
                return True, " ".join(argv)
            return (
                False,
                f"未检测到官方 Codex CLI（{self.config.codex_bin}）。"
                "请先安装 Codex 桌面版 / OpenAI.Codex / `npm i -g @openai/codex` 并完成登录，"
                "或在 config.yaml 中设置 acp_bridge.codex_bin。",
            )
        argv = resolve_dsh_command(
            self.config.dsh_bin,
            profile=(self.config.dsh_profile or "acp").strip() or "acp",
        )
        if not argv:
            return False, "未检测到官方 DSH CLI（@deepseek-ai/dsh）。"
        head = argv[0]
        head_ok = Path(head).is_file() or shutil.which(head) is not None
        if head_ok and Path(head).name.lower() == "cmd.exe" and len(argv) >= 3:
            target = argv[2]
            head_ok = Path(target).is_file() or shutil.which(target) is not None
        if head_ok:
            return True, " ".join(argv[:2])
        return (
            False,
            f"未检测到官方 DSH CLI（{self.config.dsh_bin}）。"
            "请先在宿主机安装 npm i -g @deepseek-ai/dsh 并完成登录，或在 config.yaml 中设置 acp_bridge.dsh_bin。",
        )

    async def set_backend(
        self,
        session_key: str,
        backend: str,
        *,
        prewarm_now: bool | None = None,
    ) -> dict[str, Any]:
        """Hot-switch active agent backend ('agy', 'dsh', or 'codex', or ''/'default') for session_key."""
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
            lock = self._lock_for(session_key)
            async with lock:
                live = self._processes.pop(session_key, None)
                if live is not None:
                    pid = live.proc.pid
                    await live.close_gracefully(wait_timeout=3.0)
                    self._untrack_child_pid(pid, backend=old_backend)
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

    async def set_model(self, session_key: str, model_slug: str) -> bool:
        """Update model override for session_key.

        Hot-switches in-place when the resolved persona stays the same;
        cycles to the target persona's isolated session when switching across personas.
        Returns True if the active persona changed.
        """
        eff_backend = self.effective_backend(session_key)
        eff_disp = self.backend_display_name_for(session_key)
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

        if eff_backend == "codex" and not persona_changed:
            live = self._processes.get(session_key)
            if isinstance(live, _LiveCodexAppServerProcess) and live.alive and live.conversation_id:
                resolved = self._match_model_value(slug, live.available_models) if slug else live.default_model
                live.current_model = resolved
                if resolved and resolved in live.efforts_by_model:
                    live.available_efforts = list(live.efforts_by_model[resolved])
                logger.info("Hot-switched Codex model for %s -> %s", session_key, resolved or "(default)")
                return False

        if eff_backend != "codex" and not persona_changed:
            live = self._processes.get(session_key)
            if isinstance(live, _LiveAcpProcess) and live.alive and live.conversation_id and live.backend == eff_backend and slug:
                try:
                    await self._apply_live_model(live, slug)
                    logger.info("Hot-switched %s ACP model for %s -> %s", eff_disp, session_key, slug)
                    return False
                except Exception as exc:
                    logger.warning("ACP hot set_model failed (%s); recycling process.", exc)

        lock = self._lock_for(session_key)
        async with lock:
            live = self._processes.pop(session_key, None)
            if live is not None:
                pid = live.proc.pid
                old_b = getattr(live, "backend", eff_backend)
                await live.close_gracefully(wait_timeout=3.0)
                self._untrack_child_pid(pid, backend=old_b)
        if self.config.prewarm_on_startup and int(self.config.idle_timeout_seconds) < 0:
            asyncio.create_task(self._safe_prewarm(session_key), name=f"{eff_backend}:prewarm:{session_key[:8]}")
        return persona_changed

    async def set_effort(self, session_key: str, effort: str) -> None:
        """Update reasoning effort override for session_key (hot-switched in-place when warm)."""
        eff_backend = self.effective_backend(session_key)
        eff_disp = self.backend_display_name_for(session_key)
        val = effort.strip().lower()
        ekey = self._model_storage_key(session_key)
        if val:
            self._efforts[ekey] = val
        else:
            self._efforts.pop(ekey, None)
        self._save_sessions()

        if eff_backend == "codex":
            live = self._processes.get(session_key)
            if isinstance(live, _LiveCodexAppServerProcess) and live.alive and live.conversation_id:
                live.current_effort = val
                logger.info("Hot-switched Codex effort for %s -> %s", session_key, val or "(default)")
                return

        if eff_backend != "codex":
            live = self._processes.get(session_key)
            if isinstance(live, _LiveAcpProcess) and live.alive and live.conversation_id and live.backend == eff_backend and val:
                try:
                    await self._apply_live_effort(live, val)
                    logger.info("Hot-switched %s ACP effort for %s -> %s", eff_disp, session_key, val)
                    return
                except Exception as exc:
                    logger.warning("ACP hot set_effort failed (%s); recycling process.", exc)

        lock = self._lock_for(session_key)
        async with lock:
            live = self._processes.pop(session_key, None)
            if live is not None:
                pid = live.proc.pid
                old_b = getattr(live, "backend", eff_backend)
                await live.close_gracefully(wait_timeout=3.0)
                self._untrack_child_pid(pid, backend=old_b)
        if self.config.prewarm_on_startup and int(self.config.idle_timeout_seconds) < 0:
            asyncio.create_task(self._safe_prewarm(session_key), name=f"{eff_backend}:prewarm:{session_key[:8]}")

    async def _safe_prewarm(self, session_key: str) -> None:
        try:
            await self.prewarm(session_key)
        except Exception as exc:
            logger.warning("Background %s prewarm failed for %s: %s", self.backend_display_name_for(session_key), session_key, exc)

    def _schedule_idle_close(
        self,
        session_key: str,
        live: _LiveAcpProcess | _LiveCodexAppServerProcess,
    ) -> None:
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
        live = await self._ensure_acp_session(session_key)
        if not allow_steer or not self.supports_steering_for(session_key):
            while live.active_turn is not None and live.alive:
                await live.idle_event.wait()
            live = await self._ensure_acp_session(session_key)

        eff_disp = "DSH" if live.backend == "dsh" else "AGY"
        live.cancel_idle_timer()
        rid = live.alloc_rpc_id()
        turn = _AcpTurnState(rpc_id=rid, on_step=on_step, on_text=on_text)

        prev = live.active_turn
        if prev is not None:
            prev.superseded = True
            logger.info(
                "Steering active %s ACP turn (prev rpc_id=%d -> new rpc_id=%d) for session=%s.",
                eff_disp,
                prev.rpc_id,
                rid,
                session_key,
            )

        live.active_turn = turn
        live.idle_event.clear()
        self._busy_keys.add(session_key)
        started = time.monotonic()
        raw_idle = float(timeout_override if timeout_override is not None else self.config.turn_timeout_seconds)
        idle_timeout = max(0.05, raw_idle)
        max_wall = float(self.config.turn_max_wall_seconds) if timeout_override is None else 0.0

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
                label=eff_disp,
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
                    eff_disp,
                    duration,
                    session_key,
                )
                try:
                    await live.notify("session/cancel", {"sessionId": live.conversation_id})
                except Exception as exc:
                    logger.debug("ACP session/cancel after timeout failed: %s", exc)
                if cancel_grace_seconds > 0 and not rpc_fut.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(rpc_fut), timeout=cancel_grace_seconds)
                    except (asyncio.TimeoutError, Exception):
                        pass
                if rpc_fut.done() and not rpc_fut.cancelled():
                    try:
                        rpc_fut.exception()
                    except Exception:
                        pass
                if not rpc_fut.done():
                    logger.warning(
                        "%s ACP subprocess ignored session/cancel for %.1fs; terminating stuck process (pid=%s).",
                        eff_disp,
                        cancel_grace_seconds,
                        live.proc.pid,
                    )
                    live.discard_rpc(rid)
                    pid = live.proc.pid
                    if self._processes.get(session_key) is live:
                        self._processes.pop(session_key, None)
                    await live.terminate()
                    self._untrack_child_pid(pid, backend=live.backend)
            if live.active_turn is turn:
                live.active_turn = None
                live.idle_event.set()
                self._busy_keys.discard(session_key)
            if not live.alive:
                live.discard_rpc(rid)
                pid = live.proc.pid
                if self._processes.get(session_key) is live:
                    self._processes.pop(session_key, None)
                await live.terminate()
                self._untrack_child_pid(pid, backend=live.backend)
            raise
        except Exception:
            if live.active_turn is turn:
                live.active_turn = None
                live.idle_event.set()
                self._busy_keys.discard(session_key)
            if not live.alive:
                live.discard_rpc(rid)
                pid = live.proc.pid
                if self._processes.get(session_key) is live:
                    self._processes.pop(session_key, None)
                await live.terminate()
                self._untrack_child_pid(pid, backend=live.backend)
            raise
        finally:
            if rpc_fut.done() and not rpc_fut.cancelled():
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
            self._busy_keys.discard(session_key)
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
            if is_current and self._processes.get(session_key) is live:
                self._processes.pop(session_key, None)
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
        stop_reason = str(res.get("stopReason") or "end_turn").lower()
        final_text = "".join(turn.text_parts).strip()

        if stop_reason == "cancelled":
            if is_current:
                self._schedule_idle_close(session_key, live)
            return AcpTurnResult(
                conversation_id=live.conversation_id,
                status="CANCELLED",
                response=final_text,
                duration_seconds=duration,
                tool_names=list(turn.tool_names),
                cancelled=True,
            )

        if is_current:
            self._schedule_idle_close(session_key, live)

        return AcpTurnResult(
            conversation_id=live.conversation_id,
            status="SUCCESS",
            response=final_text,
            duration_seconds=duration,
            num_turns=1,
            tool_names=list(turn.tool_names),
        )

    async def _ask_codex(
        self,
        session_key: str,
        prompt: str,
        *,
        allow_steer: bool = True,
        on_step: StepCallback | None = None,
        on_text: TextCallback | None = None,
    ) -> AcpTurnResult:
        live = await self._ensure_codex_session(session_key)
        if prompt.strip().lower().startswith("/compact"):
            started = time.monotonic()
            self._busy_keys.add(session_key)
            try:
                await live.compact_thread()
            finally:
                self._busy_keys.discard(session_key)
            self._schedule_idle_close(session_key, live)
            return AcpTurnResult(
                conversation_id=live.conversation_id,
                status="SUCCESS",
                response="",
                duration_seconds=time.monotonic() - started,
                num_turns=1,
            )

        cwd = str(Path(self.config.workdir).resolve()) if self.config.workdir else str(Path.cwd().resolve())
        sandbox_mode = (
            "danger-full-access"
            if self.config.dangerously_skip_permissions
            else (self.config.codex_sandbox or "workspace-write")
        )
        model_val = self.effective_model(session_key)
        if model_val and live.available_models:
            model_val = self._match_model_value(model_val, live.available_models)
        effort_val = self.effective_effort(session_key)
        timeout = max(0.05, float(self.config.turn_timeout_seconds))
        max_wall = float(self.config.turn_max_wall_seconds)

        self._busy_keys.add(session_key)
        try:
            raw = await live.run_turn(
                prompt,
                cwd=cwd,
                model=model_val,
                effort=effort_val,
                approval_policy=self.config.codex_approval_policy,
                sandbox_mode=sandbox_mode,
                allow_steer=allow_steer,
                timeout=timeout,
                max_wall_timeout=max_wall,
                on_step=on_step,
                on_text=on_text,
            )
        except Exception:
            if not live.alive:
                pid = live.proc.pid
                if self._processes.get(session_key) is live:
                    self._processes.pop(session_key, None)
                await live.terminate()
                self._untrack_child_pid(pid, backend="codex")
            raise
        finally:
            if live.active_turn is None:
                self._busy_keys.discard(session_key)

        result = AcpTurnResult(**raw)
        if not result.superseded and not result.cancelled:
            if result.ok:
                self._schedule_idle_close(session_key, live)
            elif self._processes.get(session_key) is live and not live.alive:
                self._processes.pop(session_key, None)
                pid = live.proc.pid
                await live.close_gracefully(wait_timeout=3.0)
                self._untrack_child_pid(pid, backend="codex")
        elif result.cancelled and live.active_turn is None:
            self._schedule_idle_close(session_key, live)
        return result

    async def ask(
        self,
        session_key: str,
        prompt: str,
        *,
        allow_steer: bool = True,
        on_step: StepCallback | None = None,
        on_text: TextCallback | None = None,
    ) -> AcpTurnResult:
        if self.use_codex_for(session_key):
            return await self._ask_codex(
                session_key,
                prompt,
                allow_steer=allow_steer,
                on_step=on_step,
                on_text=on_text,
            )
        return await self._ask_acp(
            session_key,
            prompt,
            allow_steer=allow_steer,
            on_step=on_step,
            on_text=on_text,
        )

    async def compact_session(self, session_key: str, *, timeout: float = 180.0) -> dict[str, Any]:
        """Compact the active conversation for `session_key` across AGY, DSH, or Codex."""
        eff_backend = self.effective_backend(session_key)
        if self.is_busy(session_key):
            return {"ok": False, "skipped": "busy", "backend": eff_backend}

        conv_id = self.get_conversation_id(session_key) or ""
        if not conv_id:
            return {"ok": False, "skipped": "no_session", "backend": eff_backend}

        before = self.get_context_usage(session_key)
        started = time.monotonic()

        if eff_backend == "codex":
            live = await self._ensure_codex_session(session_key)
            if live.active_turn is not None:
                return {"ok": False, "skipped": "busy", "backend": "codex", "conversation_id": conv_id}
            self._busy_keys.add(session_key)
            try:
                await live.compact_thread(timeout=max(5.0, float(timeout)))
            finally:
                self._busy_keys.discard(session_key)
            self._schedule_idle_close(session_key, live)
        else:
            live = await self._ensure_acp_session(session_key)
            if live.active_turn is not None:
                return {"ok": False, "skipped": "busy", "backend": eff_backend, "conversation_id": conv_id}
            prev_live_usage = live.context_usage
            res = await self._ask_acp(
                session_key,
                "/compact",
                allow_steer=False,
                timeout_override=max(5.0, float(timeout)),
            )
            if res.cancelled or res.superseded:
                return {
                    "ok": False,
                    "skipped": "interrupted",
                    "backend": eff_backend,
                    "conversation_id": conv_id,
                    "before": before,
                }
            if not res.ok:
                return {
                    "ok": False,
                    "error": res.error or res.status or "compact failed",
                    "backend": eff_backend,
                    "conversation_id": conv_id,
                    "before": before,
                }
            if live.backend == "agy" and live.context_usage == prev_live_usage:
                live.context_usage = None

        after = self.get_context_usage(session_key)
        return {
            "ok": True,
            "backend": eff_backend,
            "conversation_id": conv_id,
            "before": before,
            "after": after,
            "duration_seconds": time.monotonic() - started,
        }

    async def abort(self, session_key: str, *, force_kill: bool = False) -> bool:
        live = self._processes.get(session_key)
        if live is None:
            return False
        if isinstance(live, _LiveCodexAppServerProcess) and not force_kill and live.alive and live.conversation_id:
            if live.active_turn is not None:
                try:
                    ok = await live.interrupt_turn()
                    if ok:
                        return True
                except Exception as exc:
                    logger.warning("Codex turn/interrupt failed (%s); falling back to terminate.", exc)
            else:
                return False
        if isinstance(live, _LiveAcpProcess) and not force_kill and live.alive and live.conversation_id:
            if live.active_turn is not None:
                try:
                    await live.notify("session/cancel", {"sessionId": live.conversation_id})
                    return True
                except Exception as exc:
                    logger.warning("ACP session/cancel failed (%s); falling back to terminate.", exc)
            else:
                return False

        self._processes.pop(session_key, None)
        pid = live.proc.pid
        old_b = getattr(live, "backend", self.effective_backend(session_key))
        await live.terminate()
        self._untrack_child_pid(pid, backend=old_b)
        return True

    async def reset(self, session_key: str) -> None:
        await self.abort(session_key, force_kill=True)
        eff_backend = self.effective_backend(session_key)
        pkey, _, _ = self.resolve_persona(session_key, backend=eff_backend)
        conv_key = self._conv_storage_key(session_key, pkey, backend=eff_backend)
        if conv_key in self._conversations:
            self._conversations.pop(conv_key, None)
            self._save_sessions()
        if self.config.prewarm_on_startup and int(self.config.idle_timeout_seconds) < 0:
            asyncio.create_task(self._safe_prewarm(session_key), name=f"{eff_backend}:prewarm:{session_key[:8]}")

    async def shutdown(self) -> None:
        items = list(self._processes.items())
        self._processes.clear()
        for _, live in items:
            pid = live.proc.pid
            old_b = getattr(live, "backend", self.backend)
            await live.close_gracefully(wait_timeout=3.0)
            self._untrack_child_pid(pid, backend=old_b)
        if self._job is not None:
            self._job.close()
            self._job = None
