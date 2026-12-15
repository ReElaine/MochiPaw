from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mochipaw.bridge.acp_process import AcpTurnResult, StepCallback, TextCallback
from mochipaw.bridge.codex_app_server import (
    _LiveCodexAppServerProcess,
    build_codex_app_server_command,
    build_codex_subprocess_env,
    resolve_codex_base_command,
)
from mochipaw.bridge.process_utils import windows_no_window_kwargs
from mochipaw.bridge.providers.base import (
    AgentProvider,
    ProviderCapabilities,
    check_command_argv_available,
    match_model_value,
)

if TYPE_CHECKING:
    from mochipaw.bridge.acp_runner import AcpRunner
    from mochipaw.config import AcpBridgeConfig

logger = logging.getLogger(__name__)


def _load_mochipaw_rules_text(workdir: str) -> str:
    candidates: list[Path] = []
    if workdir:
        candidates.append(
            Path(workdir).resolve() / "integrations" / "agy-plugin" / "mochipaw" / "rules" / "AGENTS.md"
        )
    candidates.append(
        Path(__file__).resolve().parents[4] / "integrations" / "agy-plugin" / "mochipaw" / "rules" / "AGENTS.md"
    )
    for cand in candidates:
        if cand.is_file():
            try:
                return cand.read_text(encoding="utf-8-sig").strip()
            except Exception as exc:
                logger.debug("Failed to read MochiPaw rules %s: %s", cand, exc)
    return ""


class CodexProvider(AgentProvider):
    """OpenAI Codex App Server (`codex app-server --listen stdio://`) backend provider."""

    id = "codex"
    display_name = "Codex"
    aliases = ("codex", "openai", "openai-codex")
    capabilities = ProviderCapabilities(
        supports_steering=True,
        supports_usage_cli=False,
        supports_account_usage=True,
        supports_compact=True,
        supports_dynamic_mcp=True,
        requires_plugin_sync=False,
        uses_codex_protocol=True,
        plugin_sync_skip_note="ℹ️ Codex 后端通过 App Server -c 覆盖自动挂载本地 MCP，无需插件同步",
    )
    persona_fallback_keys = ("codex", "openai", "gpt", "default")
    default_efforts = (
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "xhigh"),
    )
    prewarm_log_label = "Codex App Server"

    def resolve_base_command(self, config: AcpBridgeConfig) -> list[str]:
        return resolve_codex_base_command(config.codex_bin)

    def check_available(self, config: AcpBridgeConfig) -> tuple[bool, str]:
        argv = resolve_codex_base_command(config.codex_bin)
        if not argv:
            return False, "未检测到官方 Codex CLI。"
        if check_command_argv_available(argv):
            return True, " ".join(argv)
        return (
            False,
            f"未检测到官方 Codex CLI（{config.codex_bin}）。"
            "请先安装 Codex 桌面版 / OpenAI.Codex / `npm i -g @openai/codex` 并完成登录，"
            "或在 config.yaml 中设置 acp_bridge.codex_bin。",
        )

    def matches_live(self, live: Any, expected_persona: str) -> bool:
        return (
            isinstance(live, _LiveCodexAppServerProcess)
            and live.alive
            and bool(live.conversation_id)
            and live.persona_key == expected_persona
        )

    def _cache_metadata(
        self,
        runner: AcpRunner,
        live: _LiveCodexAppServerProcess,
        *,
        models: list[tuple[str, str]] | None = None,
        efforts_by_model: dict[str, list[tuple[str, str]]] | None = None,
        default_model: str = "",
    ) -> None:
        m_list = list(models if models is not None else live.available_models)
        if m_list:
            runner._cached_models_by_backend[self.id] = m_list
            runner._cached_models_ts_by_backend[self.id] = time.monotonic()
        e_map = efforts_by_model if efforts_by_model is not None else live.efforts_by_model
        for mid, effs in e_map.items():
            if effs:
                runner._cached_codex_efforts_by_model[mid] = list(effs)
        d_model = default_model or live.default_model
        if d_model:
            runner._cached_default_model_by_backend[self.id] = d_model
        target_m = live.current_model or d_model or (m_list[0][0] if m_list else "")
        if target_m and target_m in runner._cached_codex_efforts_by_model:
            runner._cached_efforts_by_backend[self.id] = list(runner._cached_codex_efforts_by_model[target_m])

    def invalidate_cache(self, runner: AcpRunner) -> None:
        runner._cached_codex_efforts_by_model.clear()

    def available_efforts(self, runner: AcpRunner, session_key: str | None = None) -> list[tuple[str, str]]:
        cur_model = runner.effective_model(session_key)
        if session_key:
            live = runner._processes.get(session_key)
            if isinstance(live, _LiveCodexAppServerProcess) and live.alive:
                m = cur_model or live.current_model or live.default_model
                if m and m in live.efforts_by_model and live.efforts_by_model[m]:
                    return list(live.efforts_by_model[m])
                if live.available_efforts:
                    return list(live.available_efforts)
        m_lookup = cur_model or runner._cached_default_model_by_backend.get(self.id, "")
        if m_lookup and m_lookup in runner._cached_codex_efforts_by_model:
            return list(runner._cached_codex_efforts_by_model[m_lookup])
        cached = runner._cached_efforts_by_backend.get(self.id)
        if cached:
            return list(cached)
        return list(self.default_efforts)

    async def spawn_and_init(self, runner: AcpRunner, session_key: str) -> _LiveCodexAppServerProcess:
        persona_key, persona_disp, persona_prompt = runner.resolve_persona(session_key, backend=self.id)
        base_cmd = runner._base_cli_cmd(self.id)
        cmd = build_codex_app_server_command(
            base_cmd,
            mcp_url=runner._mcp_url,
            mcp_token=runner._mcp_token,
            approval_policy=runner.config.codex_approval_policy,
        )
        cwd = str(Path(runner.config.workdir).resolve()) if runner.config.workdir else str(Path.cwd().resolve())
        env = build_codex_subprocess_env(proxy_url=runner.config.proxy_url, mcp_token=runner._mcp_token)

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
        runner._assign_child_to_job(proc.pid)
        runner._track_child_pid(proc.pid, backend=self.id)
        live = _LiveCodexAppServerProcess(
            proc=proc,
            auto_approve_all=bool(runner.config.dangerously_skip_permissions),
        )
        try:
            await live.initialize()
            try:
                models, efforts_by_model, def_model = await live.fetch_models()
                self._cache_metadata(
                    runner,
                    live,
                    models=models,
                    efforts_by_model=efforts_by_model,
                    default_model=def_model,
                )
            except Exception as exc:
                logger.warning("Codex model/list during init failed: %s", exc)

            conv_key = self.format_conv_storage_key(session_key, persona_key)
            saved_cid = runner._conversations.get(conv_key, "")
            model_val = runner.effective_model(session_key)
            if model_val and live.available_models:
                model_val = match_model_value(model_val, live.available_models)
            sandbox_mode = (
                "danger-full-access"
                if runner.config.dangerously_skip_permissions
                else (runner.config.codex_sandbox or "workspace-write")
            )
            rules_text = _load_mochipaw_rules_text(runner.config.workdir)
            dev_inst = "\n\n".join(p.strip() for p in (rules_text, persona_prompt) if p and p.strip())
            tid = await live.start_or_resume_thread(
                cwd=cwd,
                saved_thread_id=saved_cid,
                model=model_val,
                approval_policy=runner.config.codex_approval_policy,
                sandbox_mode=sandbox_mode,
                developer_instructions=dev_inst,
            )
            live.persona_key = persona_key
            live.current_model = model_val or live.default_model
            live.current_effort = runner.effective_effort(session_key)
            if live.current_model and live.current_model in live.efforts_by_model:
                live.available_efforts = list(live.efforts_by_model[live.current_model])
            if persona_key:
                logger.info(
                    "Initialized Codex thread %s with persona=%s (%s).",
                    tid[:12],
                    persona_disp,
                    persona_key,
                )
            if runner._conversations.get(conv_key) != tid:
                runner._conversations[conv_key] = tid
                runner._save_sessions()
            return live
        except Exception:
            pid = live.proc.pid
            await live.terminate()
            runner._untrack_child_pid(pid, backend=self.id)
            raise

    async def list_models(
        self,
        runner: AcpRunner,
        *,
        session_key: str | None = None,
        force_refresh: bool = False,
        now: float,
    ) -> list[tuple[str, str]]:
        target_key = session_key or next(
            (
                k
                for k, p in runner._processes.items()
                if isinstance(p, _LiveCodexAppServerProcess) and p.backend == self.id
            ),
            "__probe__",
        )
        if not force_refresh and target_key in runner._processes:
            live = runner._processes.get(target_key)
            if isinstance(live, _LiveCodexAppServerProcess) and live.alive and live.available_models:
                runner._cached_models_by_backend[self.id] = list(live.available_models)
                runner._cached_models_ts_by_backend[self.id] = now
                return list(live.available_models)
        live = await runner.ensure_session(target_key, backend=self.id)
        assert isinstance(live, _LiveCodexAppServerProcess)
        if force_refresh or not live.available_models:
            models, efforts_by_model, def_model = await live.fetch_models()
            self._cache_metadata(runner, live, models=models, efforts_by_model=efforts_by_model, default_model=def_model)
        return list(live.available_models or runner._cached_models_by_backend.get(self.id) or [])

    async def get_default_model(
        self,
        runner: AcpRunner,
        *,
        session_key: str | None = None,
    ) -> tuple[str, str]:
        slug = runner._cached_default_model_by_backend.get(self.id, "")
        models = list(runner._cached_models_by_backend.get(self.id) or [])
        if session_key:
            live = runner._processes.get(session_key)
            if isinstance(live, _LiveCodexAppServerProcess) and live.alive:
                slug = live.default_model or live.current_model or slug
                if live.available_models:
                    models = list(live.available_models)
        if not slug:
            live = await runner.ensure_session(session_key or "__probe__", backend=self.id)
            assert isinstance(live, _LiveCodexAppServerProcess)
            slug = live.default_model or live.current_model
            if live.available_models:
                models = list(live.available_models)
        if not slug:
            return "", ""
        disp = next((d for s, d in models if s == slug), slug)
        return slug, disp

    async def apply_model_hot(
        self,
        runner: AcpRunner,
        live: Any,
        model_slug: str,
        session_key: str,
    ) -> bool:
        if isinstance(live, _LiveCodexAppServerProcess) and live.alive and live.conversation_id:
            resolved = match_model_value(model_slug, live.available_models) if model_slug else live.default_model
            live.current_model = resolved
            if resolved and resolved in live.efforts_by_model:
                live.available_efforts = list(live.efforts_by_model[resolved])
            logger.info("Hot-switched Codex model for %s -> %s", session_key, resolved or "(default)")
            return True
        return False

    async def apply_effort_hot(
        self,
        runner: AcpRunner,
        live: Any,
        effort_val: str,
        session_key: str,
    ) -> bool:
        if isinstance(live, _LiveCodexAppServerProcess) and live.alive and live.conversation_id:
            live.current_effort = effort_val
            logger.info("Hot-switched Codex effort for %s -> %s", session_key, effort_val or "(default)")
            return True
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
        del cancel_grace_seconds
        live = await runner.ensure_session(session_key, backend=self.id)
        assert isinstance(live, _LiveCodexAppServerProcess)
        if prompt.strip().lower().startswith("/compact"):
            started = time.monotonic()
            runner._busy_keys.add(session_key)
            try:
                await live.compact_thread()
            finally:
                runner._busy_keys.discard(session_key)
            runner._schedule_idle_close(session_key, live)
            return AcpTurnResult(
                conversation_id=live.conversation_id,
                status="SUCCESS",
                response="",
                duration_seconds=time.monotonic() - started,
                num_turns=1,
            )

        cwd = str(Path(runner.config.workdir).resolve()) if runner.config.workdir else str(Path.cwd().resolve())
        sandbox_mode = (
            "danger-full-access"
            if runner.config.dangerously_skip_permissions
            else (runner.config.codex_sandbox or "workspace-write")
        )
        model_val = runner.effective_model(session_key)
        if model_val and live.available_models:
            model_val = match_model_value(model_val, live.available_models)
        effort_val = runner.effective_effort(session_key)
        raw_idle = float(timeout_override if timeout_override is not None else runner.config.turn_timeout_seconds)
        timeout = max(0.05, raw_idle)
        max_wall = float(runner.config.turn_max_wall_seconds) if timeout_override is None else 0.0

        runner._busy_keys.add(session_key)
        try:
            raw = await live.run_turn(
                prompt,
                cwd=cwd,
                model=model_val,
                effort=effort_val,
                approval_policy=runner.config.codex_approval_policy,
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
                if runner._processes.get(session_key) is live:
                    runner._processes.pop(session_key, None)
                await live.terminate()
                runner._untrack_child_pid(pid, backend=self.id)
            raise
        finally:
            if live.active_turn is None:
                runner._busy_keys.discard(session_key)

        result = AcpTurnResult(**raw)
        if not result.superseded and not result.cancelled:
            if result.ok:
                runner._schedule_idle_close(session_key, live)
            elif runner._processes.get(session_key) is live and not live.alive:
                runner._processes.pop(session_key, None)
                pid = live.proc.pid
                await live.close_gracefully(wait_timeout=3.0)
                runner._untrack_child_pid(pid, backend=self.id)
        elif result.cancelled and live.active_turn is None:
            runner._schedule_idle_close(session_key, live)
        return result

    async def compact(
        self,
        runner: AcpRunner,
        session_key: str,
        conv_id: str,
        before: tuple[int, int] | None,
        *,
        timeout: float = 180.0,
    ) -> dict[str, Any] | None:
        del before
        live = await runner.ensure_session(session_key, backend=self.id)
        assert isinstance(live, _LiveCodexAppServerProcess)
        if live.active_turn is not None:
            return {"ok": False, "skipped": "busy", "backend": self.id, "conversation_id": conv_id}
        runner._busy_keys.add(session_key)
        try:
            await live.compact_thread(timeout=max(5.0, float(timeout)))
        finally:
            runner._busy_keys.discard(session_key)
        runner._schedule_idle_close(session_key, live)
        return None

    async def interrupt_live(self, live: Any) -> bool | None:
        if not (isinstance(live, _LiveCodexAppServerProcess) and live.alive and live.conversation_id):
            return None
        if live.active_turn is None:
            return False
        try:
            ok = await live.interrupt_turn()
            return True if ok else None
        except Exception as exc:
            logger.warning("Codex turn/interrupt failed (%s); falling back to terminate.", exc)
            return None

    async def get_account_usage(self, runner: AcpRunner, session_key: str | None = None) -> dict[str, Any]:
        live = await runner.ensure_session(session_key or "__probe__", backend=self.id)
        assert isinstance(live, _LiveCodexAppServerProcess)
        return await live.fetch_account_usage()
