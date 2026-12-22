from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from mochipaw.bridge.acp_process import _LiveAcpProcess, select_dsh_account_fallback_model
from mochipaw.bridge.agy_transcript import resolve_dsh_base_command, resolve_dsh_command
from mochipaw.bridge.providers.base import (
    BaseAcpProvider,
    ProviderCapabilities,
    check_command_argv_available,
)

if TYPE_CHECKING:
    from mochipaw.bridge.acp_runner import AcpRunner
    from mochipaw.config import AcpBridgeConfig

logger = logging.getLogger(__name__)


def _write_dsh_persona_patch(sessions_path: Path, persona_key: str, persona_prompt: str) -> str:
    safe_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", persona_key or "default").strip("_") or "default"
    patch_dir = sessions_path.parent if str(sessions_path.parent) else Path("data")
    patch_dir.mkdir(parents=True, exist_ok=True)
    patch_path = (patch_dir / f"dsh_persona_{safe_key}.yml").resolve()
    patch_data = [{"id": "system-prompt", "config": {"personaPrefix": persona_prompt}}]
    patch_text = yaml.safe_dump(patch_data, allow_unicode=True, sort_keys=False)
    if not patch_path.is_file() or patch_path.read_text(encoding="utf-8", errors="replace") != patch_text:
        patch_path.write_text(patch_text, encoding="utf-8")
    return str(patch_path)


class DshProvider(BaseAcpProvider):
    """DeepSeek Harness (`dsh --profile acp`) backend provider."""

    id = "dsh"
    display_name = "DSH"
    aliases = ("dsh", "deepseek", "deepseek-harness")
    capabilities = ProviderCapabilities(
        supports_steering=False,
        supports_usage_cli=False,
        supports_account_usage=False,
        supports_compact=True,
        supports_dynamic_mcp=True,
        requires_plugin_sync=False,
        uses_codex_protocol=False,
        default_effort_config_id="reasoning_effort",
        update_models_on_config_options=True,
        plugin_sync_skip_note="ℹ️ DSH 后端通过标准 ACP mcpServers 自动挂载本地 MCP，无需插件同步",
    )
    persona_fallback_keys = ("dsh", "deepseek", "default")
    default_efforts = (
        ("off", "Off"),
        ("low", "Low"),
        ("high", "High"),
        ("max", "Max"),
    )
    prewarm_log_label = "DSH ACP"

    def resolve_base_command(self, config: AcpBridgeConfig) -> list[str]:
        return resolve_dsh_base_command(config.dsh_bin)

    def check_available(self, config: AcpBridgeConfig) -> tuple[bool, str]:
        argv = resolve_dsh_command(
            config.dsh_bin,
            profile=(config.dsh_profile or "acp").strip() or "acp",
        )
        if not argv:
            return False, "未检测到官方 DSH CLI（@deepseek-ai/dsh）。"
        if check_command_argv_available(argv):
            return True, " ".join(argv[:2])
        return (
            False,
            f"未检测到官方 DSH CLI（{config.dsh_bin}）。"
            "请先在宿主机安装 npm i -g @deepseek-ai/dsh 并完成登录，或在 config.yaml 中设置 acp_bridge.dsh_bin。",
        )

    def build_acp_command(
        self,
        runner: AcpRunner,
        *,
        persona_key: str = "",
        persona_prompt: str = "",
    ) -> list[str]:
        extra_patches: list[str] = []
        combined_sys = "\n\n".join(p.strip() for p in (runner.rules_text, persona_prompt) if p and p.strip())
        if combined_sys:
            try:
                extra_patches.append(_write_dsh_persona_patch(runner._sessions_path, persona_key, combined_sys))
            except Exception as exc:
                logger.warning("Failed to write DSH persona patch file: %s", exc)
        raw_patch = (runner.config.dsh_patch or "").strip()
        if raw_patch:
            p = Path(raw_patch)
            if not p.is_absolute():
                base = Path(runner.config.workdir).resolve() if runner.config.workdir else Path.cwd().resolve()
                p = (base / p).resolve()
            extra_patches.append(str(p))

        profile = (runner.config.dsh_profile or "acp").strip() or "acp"
        override = runner._command_overrides_by_backend.get(self.id) or runner._command_override
        if override is not None:
            cmd = [*override, "--profile", profile]
            for patch in extra_patches:
                cmd.extend(["--patch", patch])
            return cmd
        return resolve_dsh_command(
            runner.config.dsh_bin,
            profile=profile,
            extra_patches=extra_patches,
        )

    def on_config_options_applied(self, runner: AcpRunner, live: _LiveAcpProcess) -> None:
        if live.current_model:
            runner._cached_default_model_by_backend[self.id] = live.current_model

    async def on_no_model_override(
        self,
        runner: AcpRunner,
        live: _LiveAcpProcess,
        *,
        env: dict[str, str],
    ) -> None:
        auto_model = select_dsh_account_fallback_model(live.available_models, live.current_model, env)
        if not auto_model:
            return
        try:
            await self.apply_live_model(runner, live, auto_model)
            runner._cached_default_model_by_backend[self.id] = live.current_model or auto_model
            logger.info(
                "Auto-switched DSH ACP default from deepseek-official to logged-in account model: %s",
                live.current_model or auto_model,
            )
        except Exception as exc:
            logger.warning("Auto-switching DSH ACP to deepseek-account model (%s) failed: %s", auto_model, exc)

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

        target_key = session_key or next(
            (k for k, p in runner._processes.items() if isinstance(p, _LiveAcpProcess) and p.backend == self.id),
            "__probe__",
        )
        if force_refresh and target_key in runner._processes:
            live = runner._processes.get(target_key)
            if isinstance(live, _LiveAcpProcess) and live.alive and live.backend == self.id and live.available_models:
                runner._cached_models_by_backend[self.id] = list(live.available_models)
                runner._cached_models_ts_by_backend[self.id] = now
                return list(live.available_models)
        live = await runner.ensure_session(target_key, backend=self.id)
        if live.available_models:
            runner._cached_models_by_backend[self.id] = list(live.available_models)
            runner._cached_models_ts_by_backend[self.id] = now
            return list(live.available_models)
        return list(runner._cached_models_by_backend.get(self.id) or [])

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
            if isinstance(live, _LiveAcpProcess) and live.alive and live.backend == self.id:
                slug = live.current_model or slug
                if live.available_models:
                    models = list(live.available_models)
        if not slug:
            return "", ""
        disp = next((d for s, d in models if s == slug), slug)
        return slug, disp
