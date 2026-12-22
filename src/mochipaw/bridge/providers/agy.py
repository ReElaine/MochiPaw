from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from mochipaw.bridge.acp_process import _LiveAcpProcess
from mochipaw.bridge.agy_transcript import (
    infer_agy_context_window,
    parse_agy_models_output,
    read_agy_transcript_context_usage,
    resolve_agy_binary,
)
from mochipaw.bridge.providers.base import (
    BaseAcpProvider,
    ProviderCapabilities,
    check_command_argv_available,
)

if TYPE_CHECKING:
    from mochipaw.bridge.acp_runner import AcpRunner
    from mochipaw.config import AcpBridgeConfig

logger = logging.getLogger(__name__)


class AgyProvider(BaseAcpProvider):
    """Antigravity CLI (`agy acp`) backend provider."""

    id = "agy"
    display_name = "AGY"
    aliases = ("agy", "antigravity")
    capabilities = ProviderCapabilities(
        supports_steering=True,
        supports_usage_cli=True,
        supports_account_usage=False,
        supports_compact=True,
        supports_dynamic_mcp=False,
        requires_plugin_sync=True,
        uses_codex_protocol=False,
        default_effort_config_id="thought_level",
        update_models_on_config_options=False,
    )
    persona_fallback_keys = ("default", "gemini")
    default_efforts = (
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "xhigh"),
        ("max", "max"),
    )
    legacy_unscoped_storage = True
    default_unscoped_personas = ("default", "gemini")
    prewarm_log_label = "AGY ACP"

    def resolve_base_command(self, config: AcpBridgeConfig) -> list[str]:
        return [resolve_agy_binary(config.agy_bin)]

    def check_available(self, config: AcpBridgeConfig) -> tuple[bool, str]:
        exe = resolve_agy_binary(config.agy_bin)
        if check_command_argv_available([exe]):
            return True, exe
        return (
            False,
            f"未检测到官方 AGY CLI（{config.agy_bin}），请先安装并登录 agy，或在 config.yaml 中配置 acp_bridge.agy_bin。",
        )

    def build_acp_command(
        self,
        runner: AcpRunner,
        *,
        persona_key: str = "",
        persona_prompt: str = "",
    ) -> list[str]:
        cmd = runner._base_cli_cmd(self.id)
        cmd.append("acp")
        if runner.config.dangerously_skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        return cmd

    def build_session_meta(self, persona_prompt: str, *, rules_text: str = "") -> dict[str, Any] | None:
        combined = "\n\n".join(p.strip() for p in (rules_text, persona_prompt) if p and p.strip())
        if not combined:
            return None
        return {"antigravity": {"systemPrompt": {"append": combined}}}

    async def before_model_select(self, runner: AcpRunner, live: _LiveAcpProcess, *, sid: str) -> None:
        mode_val = (runner.config.mode or "").strip()
        if mode_val and not runner.config.dangerously_skip_permissions:
            try:
                await live.rpc("session/set_mode", {"sessionId": sid, "modeId": mode_val}, timeout=10.0)
            except Exception as exc:
                logger.debug("ACP session/set_mode(%s) failed: %s", mode_val, exc)

    def on_after_compact(self, live: _LiveAcpProcess, prev_usage: tuple[int, int] | None) -> None:
        if live.context_usage == prev_usage:
            live.context_usage = None

    def read_fallback_context_usage(
        self,
        runner: AcpRunner,
        session_key: str,
        live: Any,
    ) -> tuple[int, int] | None:
        cid = ""
        if isinstance(live, _LiveAcpProcess) and live.alive and live.conversation_id:
            cid = live.conversation_id
        if not cid:
            cid = runner.get_conversation_id(session_key) or ""
        if not cid:
            return None
        default_win = infer_agy_context_window(runner.effective_model(session_key))
        return read_agy_transcript_context_usage(
            cid,
            brain_roots=runner._agy_brain_roots,
            default_window=default_win,
        )

    async def list_models(
        self,
        runner: AcpRunner,
        *,
        session_key: str | None = None,
        force_refresh: bool = False,
        now: float,
    ) -> list[tuple[str, str]]:
        if session_key and not force_refresh:
            live = runner._processes.get(session_key)
            if isinstance(live, _LiveAcpProcess) and live.alive and live.backend == self.id and live.available_models:
                runner._cached_models_by_backend[self.id] = list(live.available_models)
                runner._cached_models_ts_by_backend[self.id] = now
                return list(live.available_models)

        rc, out, err = await runner.run_cli_oneshot(["models"], timeout=30.0, backend=self.id)
        models = parse_agy_models_output(out)
        if not models and rc != 0:
            raise RuntimeError(err or out or f"agy models exited with code {rc}")
        if models:
            runner._cached_models_by_backend[self.id] = models
            runner._cached_models_ts_by_backend[self.id] = now
        return list(models)

    async def get_default_model(
        self,
        runner: AcpRunner,
        *,
        session_key: str | None = None,
    ) -> tuple[str, str]:
        rc, out, _ = await runner.run_cli_oneshot(["-p", "/model"], timeout=25.0, backend=self.id)
        if rc == 0 and out:
            parsed = parse_agy_models_output(out)
            if parsed:
                return parsed[0]
        return "", ""
