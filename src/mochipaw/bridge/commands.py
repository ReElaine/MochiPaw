from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

logger = logging.getLogger(__name__)

from mochipaw import __version__
from mochipaw.bot.qq_official import OfficialQQMessage
from mochipaw.bridge.cli_updater import (
    CliCheckResult,
    CliUpdateResult,
    check_agy_update,
    check_codex_update,
    check_dsh_update,
    check_repo_update,
    format_cli_check_summary,
    format_cli_update_summary,
    update_agy_cli,
    update_codex_cli,
    update_dsh_cli,
)
from mochipaw.bridge.codex_app_server import format_codex_usage_summary
from mochipaw.bridge.lifecycle import (
    RestartNotice,
    find_git_repo_root,
    get_git_head_info,
    run_git_pull_ff_only,
    save_restart_notice,
    sync_dependencies_if_needed,
)
from mochipaw.bridge.plugin_installer import install_agy_plugin

if TYPE_CHECKING:
    from mochipaw.bot.channel import MessageChannel
    from mochipaw.bridge.acp_runner import AcpRunner
    from mochipaw.config import AppConfig
    from mochipaw.core.registry import ToolRegistry
    from mochipaw.core.task_manager import TaskManager
    from mochipaw.room.client import RoomClient


_QUICK_COMMAND_ALIASES = frozenset(
    {
        "help",
        "帮助",
        "切换后端",
        "检查更新",
        "重启",
        "更新服务",
        "自动压缩",
        "状态",
        "停止",
        "新对话",
        "撤销新对话",
        "继续分派",
    }
)


def is_quick_command_text(text: str, *, include_aliases: bool = True) -> bool:
    """Return True if `text` starts with a slash command or (optionally) a known quick-command alias."""
    raw = (text or "").strip()
    if not raw:
        return False
    if raw.startswith("/"):
        return True
    if not include_aliases:
        return False
    head = raw.split(None, 1)[0].lower()
    return head in _QUICK_COMMAND_ALIASES


def _format_model_slug_hint(slug: str) -> str:
    s = (slug or "").strip()
    if s.startswith("[") and s.endswith("]"):
        try:
            arr = json.loads(s)
            if isinstance(arr, list) and arr:
                return "/".join(str(x) for x in arr)
        except Exception:
            pass
    return s


def _format_tokens_compact(count: int) -> str:
    n = max(0, int(count))
    if n >= 100_000:
        return f"{n / 1000:.0f}k"
    if n >= 1_000:
        return f"{n / 1000:.1f}k"
    return str(n)


def _format_auto_compact_notice(res: dict[str, Any]) -> str:
    before = res.get("before")
    after = res.get("after")
    dur = float(res.get("duration_seconds") or 0.0)
    dur_part = f"耗时 {dur:.1f}s" if dur > 0 else "完成"
    if (
        isinstance(before, tuple)
        and isinstance(after, tuple)
        and len(before) >= 1
        and len(after) >= 1
        and after[0] < before[0]
    ):
        return (
            f"🧹 已趁热缓存自动压缩上下文：{_format_tokens_compact(before[0])} → "
            f"{_format_tokens_compact(after[0])} tokens（{dur_part}）"
        )
    if isinstance(before, tuple) and len(before) >= 1 and before[0] > 0:
        return f"🧹 已趁热缓存自动压缩上下文（原 {_format_tokens_compact(before[0])} tokens，{dur_part}）"
    return f"🧹 已趁热缓存自动压缩上下文（{dur_part}）"


class BridgeCommandsMixin:
    """QQ C2C zero-quota slash command handlers for `AcpQQBridgeService`."""

    config: AppConfig
    _config_path: Path
    _repo_dir: Path | None
    acp: AcpRunner
    channel: MessageChannel
    qq: MessageChannel
    registry: ToolRegistry
    task_manager: TaskManager
    _restart_lock: asyncio.Lock
    _cli_update_lock: asyncio.Lock
    _restart_in_progress: bool
    _pending_restart_trigger: bool
    _last_shown_models: dict[tuple[str, str], list[tuple[str, str]]]
    _auto_callback_counts: dict[str, int]
    _auto_compact_tasks: dict[str, asyncio.Task[None]]
    _auto_compact_last_at: dict[str, float]
    _auto_compact_enabled_override: dict[str, bool]
    _auto_compact_running: set[str]
    _auto_compact_last_summary: dict[str, str]
    _git_pull_override: Any
    _deps_sync_override: Any
    _plugin_sync_override: Any
    _cli_check_override: Any
    _cli_update_override: Any
    room_client: RoomClient | None
    _cached_room_lead_ids: dict[str, str | None]

    def _is_admin_openid(self, openid: str) -> bool:
        allowed = [o.strip() for o in self.config.qq_official.allowed_openids if o and o.strip()]
        return bool(allowed) and openid in allowed

    def _is_admin_for_message(self, msg: OfficialQQMessage) -> bool:
        if msg.chat_type == "group" and msg.group_openid:
            allowed = [o.strip() for o in self.config.qq_official.allowed_group_admin_openids if o and o.strip()]
            return bool(allowed) and msg.user_openid in allowed
        return self._is_admin_openid(msg.user_openid)

    def _admin_denied_message(self, openid: str, cmd_name: str) -> str:
        allowed = [o.strip() for o in self.config.qq_official.allowed_openids if o and o.strip()]
        if not allowed:
            return (
                f"⛔ 出于安全保护，{cmd_name} 仅限白名单管理员使用。\n"
                f"当前 config.yaml 中 qq_official.allowed_openids 为空，请先把你的 openid 加入白名单后再执行：\n{openid}"
            )
        return f"⛔ 权限不足：仅白名单管理员可执行 {cmd_name}。"

    def _admin_denied_for_message(self, msg: OfficialQQMessage, cmd_name: str) -> str:
        if msg.chat_type == "group" and msg.group_openid:
            allowed = [o.strip() for o in self.config.qq_official.allowed_group_admin_openids if o and o.strip()]
            if not allowed:
                return (
                    f"⛔ 出于安全保护，群聊中 {cmd_name} 仅限群管理员白名单使用。\n"
                    f"当前 config.yaml 中 qq_official.allowed_group_admin_openids 为空，请先把你的 member_openid 加入白名单后再执行：\n{msg.user_openid}"
                )
            return f"⛔ 权限不足：仅 qq_official.allowed_group_admin_openids 白名单管理员可在群聊中执行 {cmd_name}。"
        return self._admin_denied_message(msg.user_openid, cmd_name)

    @staticmethod
    def _command_session_key(msg: OfficialQQMessage, session_key: str | None = None) -> str:
        if session_key:
            return session_key
        if msg.chat_type == "group" and msg.group_openid:
            return f"group:{msg.group_openid}"
        return msg.user_openid

    def _check_restart_blockers(self) -> str | None:
        active = self.task_manager.active_task()
        if active is not None:
            return f"后台任务正在运行：[{active.task_id}] {active.name} ({active.status.value})"
        return self.registry.find_restart_blocker()

    async def _check_remote_restart_blockers(self) -> str | None:
        g_client = self._ensure_game_client() if hasattr(self, "_ensure_game_client") else None  # type: ignore[attr-defined]
        if g_client is not None:
            try:
                gst = await asyncio.wait_for(g_client.status(), timeout=2.5)
                g_active = gst.get("active_tasks") or []
                if g_active:
                    first = g_active[0]
                    return f"共享游戏执行器有运行中任务：[{first.get('task_id')}] {first.get('name')}"
                blockers = gst.get("restart_blockers") or []
                if blockers:
                    return f"共享游戏执行器占用中：{blockers[0]}"
            except Exception as exc:
                logger.debug("GameHub blocker precheck skipped (%s): %s", type(exc).__name__, exc)
        return None

    async def _coordinate_hub_restarts(
        self,
        *,
        force: bool,
        only_if_stale_commit: str = "",
    ) -> list[str]:
        """Coordinate graceful restarts for connected GameHub / RoomHub and return honest per-service notes."""
        notes: list[str] = []
        g_client = self._ensure_game_client() if hasattr(self, "_ensure_game_client") else None  # type: ignore[attr-defined]
        if g_client is not None:
            should_restart = True
            if only_if_stale_commit:
                try:
                    hz = await asyncio.wait_for(g_client.healthz(), timeout=2.5)
                    h_commit = str(hz.get("commit") or "").strip()
                    should_restart = bool(h_commit and h_commit != only_if_stale_commit)
                except Exception:
                    should_restart = False
            if should_restart:
                try:
                    res = await asyncio.wait_for(g_client.restart(force=force), timeout=5.0)
                    if res.get("ok"):
                        notes.append("GameHub：✅ 已同步触发重启")
                    elif res.get("blocked"):
                        notes.append(f"GameHub：⚠️ 暂未重启（{res.get('reason') or '有活动任务'}）")
                    else:
                        notes.append(f"GameHub：⚠️ 未重启（{res.get('error') or '不支持远程重启'}）")
                except Exception as exc:
                    notes.append(f"GameHub：⚠️ 重启请求失败（{type(exc).__name__}）")

        r_client = self._ensure_room_client() if (self.config.room.enabled and hasattr(self, "_ensure_room_client")) else None  # type: ignore[attr-defined]
        if r_client is not None:
            should_restart = True
            if only_if_stale_commit:
                try:
                    hz = await asyncio.wait_for(r_client.healthz(), timeout=2.5)
                    h_commit = str(hz.get("commit") or "").strip()
                    should_restart = bool(h_commit and h_commit != only_if_stale_commit)
                except Exception:
                    should_restart = False
            if should_restart:
                try:
                    res = await asyncio.wait_for(r_client.restart(force=force), timeout=5.0)
                    if res.get("ok"):
                        notes.append("RoomHub：✅ 已同步触发重启")
                    elif res.get("blocked"):
                        notes.append(f"RoomHub：⚠️ 暂未重启（{res.get('reason') or '有进行中的群聊任务'}）")
                    else:
                        notes.append(f"RoomHub：⚠️ 未重启（{res.get('error') or '不支持远程重启'}）")
                except Exception as exc:
                    notes.append(f"RoomHub：⚠️ 重启请求失败（{type(exc).__name__}）")
        return notes

    async def _handle_restart_command(self, msg: OfficialQQMessage, arg: str) -> str:
        if not self._is_admin_for_message(msg):
            return self._admin_denied_for_message(msg, "/restart")

        tokens = {t.lower() for t in arg.split() if t.strip()}
        force = bool(tokens & {"force", "-f", "--force", "强制"})

        async with self._restart_lock:
            if self._restart_in_progress:
                return "⏳ 服务正在重启中，请勿重复触发，就绪后会自动通知你。"

            if not force:
                blocker = self._check_restart_blockers() or await self._check_remote_restart_blockers()
                if blocker:
                    return (
                        f"⚠️ 当前有任务未完成（{blocker}），已取消本次重启以防中断。\n"
                        "如需强制重启请发送：/restart force"
                    )

            prev_commit, _ = get_git_head_info(self._repo_dir)
            save_restart_notice(
                self.config.runtime.effective_state_dir(),
                RestartNotice(
                    trigger="restart",
                    openid=msg.user_openid,
                    group_openid=msg.group_openid,
                    prev_commit=prev_commit,
                    force=force,
                    requested_at=time.time(),
                ),
            )
            self._restart_in_progress = True
            self.cancel_pending_auto_compact()
            self._pending_restart_trigger = True
            return "🔄 正在重启 MochiPaw 服务，重启就绪后会自动通知你，请稍候…"

    async def _handle_check_updates_command(self, openid: str, arg: str) -> str:
        q = (arg or "").strip().lower()
        if q in ("agy", "antigravity"):
            targets = ["agy"]
            include_repo = False
        elif q in ("dsh", "deepseek"):
            targets = ["dsh"]
            include_repo = False
        elif q in ("codex", "openai", "openai-codex"):
            targets = ["codex"]
            include_repo = False
        elif q in ("cli", "tools", "backends"):
            targets = ["agy", "dsh", "codex"]
            include_repo = False
        elif q in ("", "all", "全部"):
            targets = ["agy", "dsh", "codex"]
            include_repo = True
        else:
            return "⚠️ 不支持的检查目标，可选：/update check [agy|dsh|codex|cli] 或 /version"

        async def _check_one(target: str) -> CliCheckResult:
            if self._cli_check_override is not None:
                return await self._cli_check_override(target)
            if target == "agy":
                return await check_agy_update(
                    self.config.acp_bridge,
                    agy_bin_override=self.acp._command_overrides_by_backend.get("agy"),
                )
            if target == "codex":
                return await check_codex_update(
                    self.config.acp_bridge,
                    codex_cmd_override=self.acp._command_overrides_by_backend.get("codex"),
                )
            return await check_dsh_update(
                self.config.acp_bridge,
                dsh_cmd_override=self.acp._command_overrides_by_backend.get("dsh"),
            )

        repo_task = (
            check_repo_update(
                self._repo_dir or self.config.acp_bridge.workdir,
                proxy_url=self.config.acp_bridge.proxy_url,
            )
            if include_repo
            else None
        )
        cli_tasks = [_check_one(t) for t in targets]
        if repo_task is not None:
            gathered = await asyncio.gather(repo_task, *cli_tasks)
            repo_info = gathered[0]
            cli_results = list(gathered[1:])
        else:
            repo_info = None
            cli_results = list(await asyncio.gather(*cli_tasks))

        return format_cli_check_summary(cli_results, repo_info=repo_info, app_version=__version__)

    async def _handle_cli_update_command(
        self,
        msg: OfficialQQMessage,
        targets: list[str],
        *,
        force: bool = False,
        session_key: str | None = None,
    ) -> str:
        cmd_label = "/update " + ("cli" if len(targets) > 1 else targets[0])
        if not self._is_admin_for_message(msg):
            return self._admin_denied_for_message(msg, cmd_label)

        async with self._cli_update_lock:
            if not force:
                busy_targets = [t for t in targets if self.acp.is_backend_busy(t)]
                if busy_targets:
                    lbl = " / ".join(t.upper() for t in busy_targets)
                    return (
                        f"⚠️ {lbl} 当前有正在进行的对话轮次，已暂停更新以免打断推理。\n"
                        f"请先发 /stop 或稍后重试（或发送：{cmd_label} force）。"
                    )

            results: list[CliUpdateResult] = []
            for target in targets:
                affected = await self.acp.shutdown_backend(target)
                if affected:
                    await asyncio.sleep(0.3)

                if self._cli_update_override is not None:
                    res = await self._cli_update_override(target)
                elif target == "agy":
                    res = await update_agy_cli(
                        self.config.acp_bridge,
                        agy_bin_override=self.acp._command_overrides_by_backend.get("agy"),
                    )
                elif target == "codex":
                    res = await update_codex_cli(
                        self.config.acp_bridge,
                        codex_cmd_override=self.acp._command_overrides_by_backend.get("codex"),
                    )
                else:
                    res = await update_dsh_cli(
                        self.config.acp_bridge,
                        dsh_cmd_override=self.acp._command_overrides_by_backend.get("dsh"),
                    )
                results.append(res)
                self.acp.invalidate_backend_cache(target)
                for k in [k for k in self._last_shown_models if k[1] == target]:
                    self._last_shown_models.pop(k, None)

                if res.ok and self.config.acp_bridge.prewarm_on_startup and int(self.config.acp_bridge.idle_timeout_seconds) < 0:
                    prewarm_keys = list(affected)
                    sk_self = self._command_session_key(msg, session_key)
                    if self.acp.effective_backend(sk_self) == target and sk_self not in prewarm_keys:
                        prewarm_keys.append(sk_self)
                    for sk in prewarm_keys:
                        if self.acp.effective_backend(sk) == target:
                            asyncio.create_task(
                                self.acp._safe_prewarm(sk),
                                name=f"{target}:post_update_prewarm:{sk[:8]}",
                            )

            return format_cli_update_summary(results)

    async def _handle_update_command(
        self,
        msg: OfficialQQMessage,
        arg: str,
        *,
        session_key: str | None = None,
    ) -> str:
        sk = self._command_session_key(msg, session_key)
        tokens = [t.strip() for t in arg.split() if t.strip()]
        force_tokens = {"force", "-f", "--force", "强制"}
        force = any(t.lower() in force_tokens for t in tokens)
        non_force = [t.lower() for t in tokens if t.lower() not in force_tokens]

        if non_force:
            head = non_force[0]
            sub = non_force[1] if len(non_force) > 1 else ""
            if head in ("check", "检查", "status"):
                return await self._handle_check_updates_command(sk, sub)
            if head in ("agy", "antigravity"):
                return await self._handle_cli_update_command(msg, ["agy"], force=force, session_key=sk)
            if head in ("dsh", "deepseek"):
                return await self._handle_cli_update_command(msg, ["dsh"], force=force, session_key=sk)
            if head in ("codex", "openai", "openai-codex"):
                return await self._handle_cli_update_command(msg, ["codex"], force=force, session_key=sk)
            if head in ("cli", "tools", "backends"):
                return await self._handle_cli_update_command(msg, ["agy", "dsh", "codex"], force=force, session_key=sk)
            return (
                f"⚠️ 未知 /update 子命令 '{head}'。"
                "可用：/update [force] | /update check | /update agy | /update dsh | /update codex | /update cli"
            )

        if not self._is_admin_for_message(msg):
            return self._admin_denied_for_message(msg, "/update")

        async with self._restart_lock:
            if self._restart_in_progress:
                return "⏳ 服务正在更新/重启中，请勿重复触发，就绪后会自动通知你。"

            if not force:
                blocker = self._check_restart_blockers() or await self._check_remote_restart_blockers()
                if blocker:
                    return (
                        f"⚠️ 当前有任务未完成（{blocker}），已暂停热更新以防中断。\n"
                        "如需强制更新并重启请发送：/update force"
                    )

            repo_root = self._repo_dir or find_git_repo_root(self.config.acp_bridge.workdir or Path.cwd())
            if repo_root is None:
                return "❌ 未定位到 Git 仓库根目录，无法执行 /update。"

            self._restart_in_progress = True
            try:
                if self._git_pull_override is not None:
                    res = await self._git_pull_override(repo_root)
                else:
                    res = await run_git_pull_ff_only(
                        repo_root,
                        proxy_url=self.config.acp_bridge.proxy_url,
                        timeout=60.0,
                    )
            except Exception as exc:
                self._restart_in_progress = False
                return f"❌ 执行 git pull 时出错：{type(exc).__name__}: {exc}"

            if not res.ok:
                self._restart_in_progress = False
                return f"❌ 拉取更新失败，已中止更新（未覆盖本地文件）：\n{res.error_output[:1200]}"

            startup_commit = str(getattr(self, "_startup_commit", "") or "").strip()
            disk_commit = str(res.new_commit or "").strip()
            stale_self = bool(startup_commit and disk_commit and startup_commit != disk_commit)

            if not res.updated and not stale_self:
                stale_hub_notes = await self._coordinate_hub_restarts(
                    force=force,
                    only_if_stale_commit=disk_commit,
                )
                self._restart_in_progress = False
                shown = res.new_oneline or disk_commit or "unknown"
                if stale_hub_notes:
                    return (
                        f"✅ 本实例已在最新版本 {shown}，已为版本落后的共享服务同步触发重启：\n"
                        + "\n".join(f"• {n}" for n in stale_hub_notes)
                    )
                return f"✅ 当前已是最新版本 {shown}，无需重启。"

            effective_old = (res.old_commit if res.updated else startup_commit) or res.old_commit
            plugin_synced = False
            plugin_note = ""
            if self._plugin_sync_override is not None or self.acp.requires_plugin_sync:
                if not self.config.acp_bridge.agy_plugin_sync:
                    plugin_note = "ℹ️ 已关闭 agy_plugin_sync，跳过全局 AGY 插件同步"
                else:
                    try:
                        if self._plugin_sync_override is not None:
                            self._plugin_sync_override()
                        else:
                            install_agy_plugin(config=self.config, config_path=self._config_path, mode="http")
                        plugin_synced = True
                        plugin_note = "✅ AGY 插件与规则已同步"
                    except Exception as exc:
                        plugin_note = f"⚠️ 插件同步出现警告（重启启动时将自动重试）：{exc}"
            else:
                plugin_note = self.acp.provider_for().capabilities.plugin_sync_skip_note

            deps_note = ""
            if res.deps_changed:
                try:
                    if self._deps_sync_override is not None:
                        _, deps_note = await self._deps_sync_override(repo_root)
                    else:
                        _, deps_note = await sync_dependencies_if_needed(
                            repo_root,
                            proxy_url=self.config.acp_bridge.proxy_url,
                        )
                except Exception as exc:
                    deps_note = f"依赖清单有变更，自动同步失败：{exc}"

            peer_notes = await self._coordinate_hub_restarts(force=force)

            save_restart_notice(
                self.config.runtime.effective_state_dir(),
                RestartNotice(
                    trigger="update",
                    openid=msg.user_openid,
                    group_openid=msg.group_openid,
                    prev_commit=effective_old,
                    target_commit=disk_commit,
                    commits_summary=res.commits_summary,
                    plugin_synced=plugin_synced,
                    deps_note=deps_note,
                    peer_notes=peer_notes,
                    force=force,
                    requested_at=time.time(),
                ),
            )
            self.cancel_pending_auto_compact()
            self._pending_restart_trigger = True

            if res.updated:
                reply_lines = [f"⬆️ 已拉取最新代码（{effective_old} → {disk_commit}）："]
            else:
                reply_lines = [f"🔄 检测到本地代码已更新（运行中 {effective_old} → 磁盘 {disk_commit}），准备重启加载新版本："]
            if res.commits_summary:
                reply_lines.append(res.commits_summary[:600])
            if plugin_note:
                reply_lines.append(plugin_note)
            if deps_note:
                reply_lines.append(f"📦 {deps_note}")
            for pn in peer_notes:
                reply_lines.append(f"• {pn}")
            if self.config.room.enabled:
                reply_lines.append("💡 如还有其他共享本仓库的兄弟 Bot，请分别发送 /update 同步重启。")
            reply_lines.append("🔄 正在重启本服务以生效，就绪后会自动通知你，请稍候…")
            return "\n".join(reply_lines)

    async def _handle_autocompact_command(self, openid: str, arg: str) -> str:
        val = (arg or "").strip().lower()
        if not val:
            on_off = "开启" if self.is_auto_compact_enabled(openid) else "关闭"
            tok_th = int(self.config.acp_bridge.auto_compact_threshold_tokens)
            ratio_th = float(self.config.acp_bridge.auto_compact_threshold_ratio)
            delay_s = int(self.config.acp_bridge.auto_compact_idle_delay_seconds)
            cd_s = int(self.config.acp_bridge.auto_compact_cooldown_seconds)
            th_parts: list[str] = []
            if tok_th > 0:
                th_parts.append(f"≥{_format_tokens_compact(tok_th)} tokens")
            if ratio_th > 0:
                th_parts.append(f"≥{ratio_th * 100:.0f}% 窗口")
            th_desc = " 或 ".join(th_parts) if th_parts else "已关闭阈值"
            notify_desc = "开启" if self.config.acp_bridge.auto_compact_notify else "关闭（默认静默，可在配置中开启 auto_compact_notify）"
            lines = [
                f"🧹 趁热缓存自动压缩：当前{on_off}",
                f"• 触发条件：{th_desc}，回复后空闲 {delay_s}s 执行（冷却 {cd_s}s）",
                f"• 完成通知：{notify_desc}",
            ]
            ctx_usage = self.acp.get_context_usage(openid)
            if ctx_usage and ctx_usage[1] > 0:
                used, size = ctx_usage
                pct = used / size * 100.0
                lines.append(f"• 当前上下文：{used:,} / {size:,} tokens（{pct:.1f}%）")
            pending = self._auto_compact_tasks.get(openid)
            if pending is not None and not pending.done():
                lines.append("• 待命状态：已排期，等待空闲窗口自动压缩（发任意新消息会自动取消）")
            last_sum = self._auto_compact_last_summary.get(openid)
            if last_sum:
                lines.append(f"• 最近记录：{last_sum}")
            lines.append("用法：/autocompact on | off | now")
            return "\n".join(lines)

        if val in ("on", "1", "true", "开", "开启", "enable"):
            self._auto_compact_enabled_override[openid] = True
            return "✅ 已开启空闲自动压缩上下文。"
        if val in ("off", "0", "false", "关", "关闭", "disable"):
            self._auto_compact_enabled_override[openid] = False
            self.cancel_pending_auto_compact(openid)
            return "✅ 已关闭空闲自动压缩上下文。"
        if val in ("now", "run", "立即", "立刻", "执行"):
            self.cancel_pending_auto_compact(openid)
            if self.acp.is_busy(openid) or openid in self._auto_compact_running:
                return "⚠️ 当前有正在进行的推理或压缩轮次，请稍后再试或先发 /stop。"
            lock = self._lock_for(openid)
            async with lock:
                if self.acp.is_busy(openid) or openid in self._auto_compact_running:
                    return "⚠️ 当前有正在进行的推理或压缩轮次，请稍后再试或先发 /stop。"
                self._auto_compact_running.add(openid)
                try:
                    res = await self.acp.compact_session(openid)
                finally:
                    self._auto_compact_running.discard(openid)
            if res.get("skipped") == "no_session":
                return "ℹ️ 当前还没有建立对话上下文，无需压缩。"
            if res.get("skipped"):
                return f"ℹ️ 当前无法压缩（{res.get('skipped')}）。"
            if not res.get("ok"):
                return f"⚠️ 上下文压缩失败：{res.get('error') or '未知错误'}"
            ckey = self._auto_compact_cooldown_key(openid)
            self._auto_compact_last_at[ckey] = time.monotonic()
            notice = _format_auto_compact_notice(res)
            self._auto_compact_last_summary[openid] = notice
            return notice
        return "⚠️ 参数无效，请使用：/autocompact [on|off|now]"

    async def _handle_backend_command(self, openid: str, arg: str) -> str:
        arg_clean = arg.strip()
        if not arg_clean:
            cur_lbl = self.acp.backend_display_name_for(openid)
            ov = self.acp.get_backend_override(openid)
            src_note = "会话热切换" if ov else "config.yaml 默认"
            warm = "热进程在线" if self.acp.is_process_warm(openid) else "待命"
            cur_model_raw = self.acp.effective_model(openid)
            cur_model = _format_model_slug_hint(cur_model_raw) if cur_model_raw else f"{cur_lbl} 默认"
            persona_lbl = self.acp.active_persona_label(openid)
            agy_ok, _ = self.acp.check_backend_available("agy")
            dsh_ok, _ = self.acp.check_backend_available("dsh")
            codex_ok, _ = self.acp.check_backend_available("codex")
            lines = [
                f"🔌 当前 Agent 后端：{cur_lbl}（{src_note} | {warm}）",
                f"🤖 当前模型：{cur_model}" + (f" | 🎭 人设：{persona_lbl}" if persona_lbl else ""),
                f"• agy — Antigravity CLI（{'✅ 可用' if agy_ok else '❌ 未检测到'}）",
                f"• dsh — DeepSeek Harness（{'✅ 可用' if dsh_ok else '❌ 未检测到'}）",
                f"• codex — Codex App Server（{'✅ 可用' if codex_ok else '❌ 未检测到'}）",
                "",
                "用法：/backend agy  |  /backend dsh  |  /backend codex  |  /backend default",
            ]
            return "\n".join(lines)

        if self.acp.is_busy(openid):
            return "⚠️ 当前有正在进行的推理轮次，请等待回复完成或先发 /stop 后再切换后端。"

        try:
            self.cancel_pending_auto_compact(openid)
            info = await self.acp.set_backend(openid, arg_clean)
        except ValueError:
            return f"⚠️ 不支持的后端 '{arg_clean}'，可选：agy | dsh | codex | default。"
        except (FileNotFoundError, RuntimeError, Exception) as exc:
            return f"⚠️ 切换后端失败：{exc}"

        new_b = info["new_backend"]
        old_b = info["old_backend"]
        lbl_map = {"agy": "AGY", "dsh": "DSH", "codex": "Codex"}
        new_lbl = lbl_map.get(new_b, new_b.upper())
        old_lbl = lbl_map.get(old_b, old_b.upper())
        status_note = "热进程已预热就绪" if info["warm"] else "已就绪（下一条消息按需拉起）"
        model_txt = _format_model_slug_hint(info["model"]) if info["model"] else f"{new_lbl} 默认"
        persona_txt = info["persona"]
        if not info["changed"]:
            return f"ℹ️ 当前已在使用 {new_lbl} 后端（模型：{model_txt}）。"

        lines = [f"✅ 已切换后端：{old_lbl} → {new_lbl}（模型：{model_txt}）"]
        if persona_txt:
            lines.append(f"🎭 人设：{persona_txt}")
        return "\n".join(lines)

    async def _handle_model_command(self, openid: str, arg: str) -> str:
        eff_backend = self.acp.effective_backend(openid)
        backend_lbl = self.acp.backend_display_name_for(openid)
        arg_clean = arg.strip()
        if arg_clean.lower() in ("default", "reset", "auto", "默认"):
            persona_changed = await self.acp.set_model(openid, "")
            default_slug, default_disp = await self.acp.get_default_model(session_key=openid)
            shown = (
                f"{default_disp} [{_format_model_slug_hint(default_slug)}]"
                if default_slug and default_disp != default_slug
                else (default_slug or f"{backend_lbl} 默认模型")
            )
            persona_lbl = self.acp.active_persona_label(openid)
            if persona_changed and persona_lbl:
                return f"✅ 已恢复默认模型：{shown}\n🎭 人设已同步切换为：{persona_lbl}"
            return f"✅ 已恢复默认模型：{shown}"

        cache_key = (openid, eff_backend)
        if arg_clean.isdigit() and cache_key in self._last_shown_models:
            models = list(self._last_shown_models[cache_key])
        else:
            try:
                models = await self.acp.list_models(session_key=openid, force_refresh=(not arg_clean))
            except Exception as exc:
                return f"⚠️ 获取 {backend_lbl} 可用模型列表失败：{exc}"

        current_override = self.acp.effective_model(openid)
        if not arg_clean:
            self._last_shown_models[cache_key] = list(models)
            active_slug = current_override
            active_label = ""
            if not active_slug:
                try:
                    def_slug, def_disp = await self.acp.get_default_model(session_key=openid)
                    active_slug = def_slug
                    active_label = (
                        f"{def_disp} [{_format_model_slug_hint(def_slug)}]（{backend_lbl} 默认）"
                        if def_slug
                        else f"{backend_lbl} 默认"
                    )
                except Exception:
                    active_label = f"{backend_lbl} 默认"
            else:
                matched_slug = self.acp._match_model_value(active_slug, models)
                active_slug = matched_slug
                disp = next((d for s, d in models if s == matched_slug), matched_slug)
                active_label = f"{disp} [{_format_model_slug_hint(matched_slug)}]"

            cur_effort = self.acp.effective_effort(openid) or "默认"
            persona_lbl = self.acp.active_persona_label(openid)
            eff_choices = "|".join(eid for eid, _ in self.acp.available_efforts(openid))
            lines = [
                f"🤖 当前模型（{backend_lbl}）：{active_label}",
                f"🧠 推理深度：{cur_effort}" + (f" | 🎭 当前人设：{persona_lbl}" if persona_lbl else ""),
                "",
                "可用模型（发 /model 序号 或 /model 关键词 即可切换）：",
            ]
            for i, (slug, display) in enumerate(models, start=1):
                mark = " ✅" if active_slug and slug == active_slug else ""
                lines.append(f"{i}. {display}  [{_format_model_slug_hint(slug)}]{mark}")
            lines.append("")
            lines.append("用法：/model 2  |  /model 关键词  |  /model default")
            lines.append(f"推理深度：/effort {eff_choices}|default")
            return "\n".join(lines)

        chosen: tuple[str, str] | None = None
        if arg_clean.isdigit():
            idx = int(arg_clean)
            if 1 <= idx <= len(models):
                chosen = models[idx - 1]
            else:
                return f"⚠️ 模型序号超出范围（1~{len(models)}），请先发 /model 查看列表。"
        else:
            q = arg_clean.lower()
            exact = [
                m
                for m in models
                if m[0].lower() == q or _format_model_slug_hint(m[0]).lower() == q or m[1].lower() == q
            ]
            if len(exact) == 1:
                chosen = exact[0]
            else:
                partial = [
                    m
                    for m in models
                    if q in m[0].lower() or q in _format_model_slug_hint(m[0]).lower() or q in m[1].lower()
                ]
                if len(partial) == 1:
                    chosen = partial[0]
                elif len(partial) > 1:
                    lines = [f"🔍 匹配到多个包含 '{arg_clean}' 的模型，请用完整名称或 /model 序号 指定："]
                    for m in partial[:10]:
                        idx_in_all = models.index(m) + 1
                        lines.append(f"{idx_in_all}. {m[1]}  [{_format_model_slug_hint(m[0])}]")
                    return "\n".join(lines)
                else:
                    return f"⚠️ 未找到模型 '{arg_clean}'，请发 /model 查看当前可用模型列表。"

        assert chosen is not None
        slug, display = chosen
        self.cancel_pending_auto_compact(openid)
        persona_changed = await self.acp.set_model(openid, slug)
        persona_lbl = self.acp.active_persona_label(openid)
        hint = _format_model_slug_hint(slug)
        if persona_changed and persona_lbl:
            return f"✅ 已切换模型：{display} [{hint}]\n🎭 人设已同步切换为：{persona_lbl}"
        return f"✅ 已切换模型：{display} [{hint}]"

    async def _handle_effort_command(self, openid: str, arg: str) -> str:
        efforts = self.acp.available_efforts(openid)
        allowed = [eid for eid, _ in efforts if eid]
        allowed_str = " | ".join(allowed)
        val = arg.strip().lower()
        if not val:
            cur = self.acp.effective_effort(openid) or "默认"
            return f"🧠 当前推理深度：{cur}\n用法：/effort {allowed_str} | default"
        if val in ("default", "reset", "auto", "默认"):
            await self.acp.set_effort(openid, "")
            return "✅ 已恢复默认推理深度。"
        matched = next((eid for eid in allowed if eid.lower() == val), None)
        if matched is None:
            return f"⚠️ 无效的推理深度 '{val}'，可选：{', '.join(allowed)} 或 default。"
        await self.acp.set_effort(openid, matched)
        return f"✅ 推理深度已设为：{matched}"

    async def _handle_usage_command(self, openid: str, cli_cmd: str = "/usage") -> str:
        eff_backend = self.acp.effective_backend(openid)
        if self.acp.supports_account_usage_for(openid):
            try:
                usage_info = await self.acp.get_account_usage(openid)
            except Exception as exc:
                return f"⚠️ 查询 {self.acp.backend_display_name_for(openid)} 配额失败：{exc}"
            return format_codex_usage_summary(
                usage_info,
                context_usage=self.acp.get_context_usage(openid),
            )

        if not self.acp.supports_usage_cli_for(openid):
            backend_lbl = self.acp.backend_display_name_for(openid)
            ctx_usage = self.acp.get_context_usage(openid)
            if ctx_usage:
                used, size = ctx_usage
                pct = (used / size * 100.0) if size > 0 else 0.0
                return (
                    f"ℹ️ 当前使用 {backend_lbl} 后端，无 AGY 账号配额统计。\n"
                    f"📊 当前会话上下文占用：{used:,} / {size:,} tokens（{pct:.1f}%）"
                )
            return f"ℹ️ 当前使用 {backend_lbl} 后端，不支持 AGY 账号配额查询。"
        try:
            rc, out, err = await self.acp.run_cli_oneshot(["-p", cli_cmd], timeout=25.0, backend=eff_backend)
        except Exception as exc:
            return f"⚠️ 查询 {cli_cmd} 失败：{exc}"
        if rc != 0 and not out:
            return f"⚠️ {cli_cmd} 返回错误：{err or f'exit={rc}'}"
        if cli_cmd == "/usage" and out:
            lines = ["📊 AGY 当前模型配额："]
            for raw in out.splitlines():
                parts = [p.strip() for p in raw.split("\t") if p.strip()]
                if len(parts) >= 3:
                    group, metric, pct = parts[0], parts[1], parts[2]
                    reset = parts[3] if len(parts) >= 4 and not parts[3].startswith("1970-") else ""
                    suffix = f"（重置: {reset}）" if reset else ""
                    lines.append(f"• {group} | {metric}: {pct}{suffix}")
                elif raw.strip():
                    lines.append(f"• {raw.strip()}")
            return "\n".join(lines)
        return out or err or f"{cli_cmd} 无返回内容。"

    async def _handle_room_command(self, msg: OfficialQQMessage, arg: str) -> str:
        rcfg = self.config.room
        if not rcfg.enabled:
            return "ℹ️ 当前实例未启用宿主机共享房间（请在 config.yaml 中设置 room.enabled: true）。"
        client = self._ensure_room_client()  # type: ignore[attr-defined]
        if client is None:
            return "⚠️ 共享房间客户端未初始化。"
        room_id = self._room_id_for_group(msg.group_openid) or (rcfg.default_room_id or "default")  # type: ignore[attr-defined]
        parts = [p for p in (arg or "").strip().split() if p]
        sub = parts[0].lower() if parts else "status"

        if sub in ("status", "info", "状态"):
            detail_mode = len(parts) >= 2 and parts[1].lower() in ("detail", "full", "debug", "详情")
            try:
                st = await client.status(room_id)
            except Exception as exc:
                return f"⚠️ 无法连接 RoomHub ({rcfg.hub_url})：{exc}"
            lead_id = st.get("lead_id")
            if isinstance(lead_id, str) and lead_id:
                self._cached_room_lead_ids[room_id] = lead_id
            persisted = st.get("persisted_lead_id")
            members = st.get("members") if isinstance(st.get("members"), list) else []
            online_cnt = sum(1 for m in members if isinstance(m, dict) and m.get("online"))
            lead_disp = next(
                (
                    str(m.get("display_name") or m.get("member_id") or "")
                    for m in members
                    if isinstance(m, dict) and m.get("member_id") == lead_id
                ),
                str(lead_id or "无"),
            )
            if detail_mode:
                lines = [
                    f"🏠 共享房间：{room_id}（{rcfg.hub_url}）",
                    f"• 现任主控：{lead_id or '无'}"
                    + (f"（持久化记录：{persisted}）" if persisted and persisted != lead_id else ""),
                    f"• 成员：{online_cnt}/{len(members)} 在线 | 历史事件：{st.get('event_count', 0)} 条（last_seq={st.get('last_seq', 0)}）",
                    f"• 活跃轮次：{st.get('active_turn_id') or '空闲'} | 待派发：{st.get('pending_jobs', 0)} | 执行中：{st.get('active_jobs', 0)}",
                ]
            else:
                member_pills = " · ".join(
                    f"{'🟢' if m.get('online') else '⚪'} {m.get('display_name') or m.get('member_id', '')}"
                    for m in members
                    if isinstance(m, dict)
                )
                pending_n = int(st.get("pending_jobs") or 0)
                active_n = int(st.get("active_jobs") or 0)
                run_txt = f"处理中（执行中 {active_n} / 待派发 {pending_n}）" if (active_n or pending_n) else "空闲"
                lines = [
                    f"🏠 共享房间：{room_id} · 主控 {lead_disp}",
                    f"• 成员：{online_cnt}/{len(members)} 在线" + (f"（{member_pills}）" if member_pills else ""),
                    f"• 状态：{run_txt}",
                ]
            if st.get("delegation_round") or st.get("paused_delegation"):
                pause_note = "（已暂停，发 /continue 续杯）" if st.get("paused_delegation") else ""
                lines.append(
                    f"• 自动分派：第 {st.get('delegation_round', 0)}/{st.get('delegation_budget', rcfg.max_delegation_rounds)} 轮{pause_note}"
                )
            if st.get("discussion_round") or st.get("paused_discussion"):
                disc_pause = "（已暂停，发 /continue 续杯）" if st.get("paused_discussion") else ""
                lines.append(
                    f"• 公开讨论：第 {st.get('discussion_round', 0)}/{st.get('discussion_budget', rcfg.max_discussion_rounds)} 轮{disc_pause}"
                )
            if st.get("peer_hops_used") or st.get("paused_peer_mentions"):
                peer_pause = "（已暂停，发 /continue 续杯）" if st.get("paused_peer_mentions") else ""
                lines.append(
                    f"• 互 @ 接龙：第 {st.get('peer_hops_used', 0)}/{st.get('peer_hop_budget', rcfg.max_peer_hops)} 跳{peer_pause}"
                )
            if st.get("decision_paused"):
                lines.append("• 决策状态：⏸️ 正在等待你的决定")
            el = st.get("election")
            if isinstance(el, dict):
                phase_lbl = "拉票发言" if el.get("phase") == "speech" else "投票表决"
                lines.append(
                    f"• 选举状态：🗳️ 进行中（{phase_lbl} | 发言 {el.get('speeches_done', 0)}/{el.get('speeches_total', 0)}）"
                )
            elif st.get("pending_inauguration"):
                lines.append("• 选举状态：👑 新任主控待发表就职感言（下次群聊消息时触发）")
            if detail_mode:
                for m in members:
                    if not isinstance(m, dict):
                        continue
                    mid = m.get("member_id", "")
                    disp = m.get("display_name") or mid
                    dot = "🟢" if m.get("online") else "⚪"
                    role_tag = "lead" if mid == lead_id else (m.get("role") or "member")
                    lines.append(f"  {dot} {disp} ({mid}) [{role_tag}] seen={m.get('last_seen_seq', 0)}")
            else:
                lines.append("（发 /room status detail 查看序列号与节点详情）")
            return "\n".join(lines)

        if sub in ("tail", "log", "logs", "history", "记录"):
            limit = 15
            if len(parts) >= 2 and parts[1].isdigit():
                limit = max(1, min(50, int(parts[1])))
            try:
                data = await client.events(room_id, limit=limit)
            except Exception as exc:
                return f"⚠️ 拉取房间 {room_id} 历史失败：{exc}"
            events = data.get("events") if isinstance(data.get("events"), list) else []
            if not events:
                return f"📜 房间 {room_id} 暂无历史记录。"
            lines = [f"📜 房间 {room_id} 最近 {len(events)} 条记录："]
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
                if meta.get("internal"):
                    continue
                seq = ev.get("seq", 0)
                kind = ev.get("kind", "")
                speaker = ev.get("speaker_name") or ev.get("speaker_id") or kind
                text = str(ev.get("text") or "").replace("\r", " ").replace("\n", " ").strip()
                if meta.get("silent"):
                    text = "（[[SKIP]] 已略过）"
                elif len(text) > 220:
                    text = text[:217] + "..."
                prefix_icon = ""
                if kind == "election_speech":
                    prefix_icon = "🎤 "
                elif kind == "election_vote":
                    prefix_icon = "🗳️ "
                elif kind == "election_inauguration":
                    prefix_icon = "🎉 "
                elif kind == "lead_changed":
                    prefix_icon = "👑 "
                lines.append(f"#{seq} {prefix_icon}[{speaker}] {text}")
            return "\n".join(lines)

        if sub in ("elect", "election", "vote", "选举"):
            if not self._is_admin_for_message(msg):
                return self._admin_denied_for_message(msg, "/room elect")
            flags = {p.lower() for p in parts[1:]}
            force = bool(flags & {"force", "-f", "--force", "强制"})
            silent = bool(flags & {"silent", "quiet", "静默", "后台"})
            is_group = bool(msg.chat_type == "group" and msg.group_openid)
            live = is_group and not silent
            if live:
                # Deposit our own ticket (reserving 1 slot for this ack reply) and pause briefly
                # so sibling bots seeing `/room elect` can also deposit their passive msg_id tickets.
                if msg.msg_id:
                    try:
                        await client.control(
                            room_id,
                            "deposit_ticket",
                            member_id=self._room_member_id(),  # type: ignore[attr-defined]
                            extra={
                                "msg_id": msg.msg_id,
                                "group_openid": msg.group_openid or "",
                                "sender_openid": msg.user_openid,
                                "event_id": msg.event_id,
                                "uses_left": 4,
                            },
                        )
                    except Exception:
                        pass
                delay_ms = max(0, int(rcfg.coalesce_window_ms or 0))
                if delay_ms > 0:
                    await asyncio.sleep(min(1.0, delay_ms / 1000.0))
            try:
                res = await client.control(
                    room_id,
                    "elect",
                    member_id=self._room_member_id(),  # type: ignore[attr-defined]
                    extra={
                        "force": force,
                        "live": live,
                        "msg_id": msg.msg_id if live else "",
                        "group_openid": (msg.group_openid or "") if live else "",
                        "sender_openid": msg.user_openid if live else "",
                        "event_id": msg.event_id if live else "",
                        "uses_left": 4 if live else 5,
                    },
                )
            except Exception as exc:
                return f"⚠️ 发起房间 {room_id} 选举失败：{exc}"
            return str(res.get("message") or ("🗳️ 已发起选举。" if res.get("ok") else "⚠️ 无法发起选举。"))

        if sub in ("lead", "setlead", "主控", "任命"):
            if not self._is_admin_for_message(msg):
                return self._admin_denied_for_message(msg, "/room lead")
            target_raw = " ".join(parts[1:]).strip()
            if not target_raw:
                return "⚠️ 用法：/room lead <成员名字或ID>（例如 /room lead Gemini）"
            try:
                res = await client.control(
                    room_id,
                    "set_lead",
                    member_id=self._room_member_id(),  # type: ignore[attr-defined]
                    extra={"target": target_raw},
                )
            except Exception as exc:
                return f"⚠️ 任命主控失败：{exc}"
            if res.get("ok") and isinstance(res.get("lead_id"), str) and res["lead_id"]:
                self._cached_room_lead_ids[room_id] = res["lead_id"]
            return str(res.get("message") or ("👑 已更新主控。" if res.get("ok") else "⚠️ 任命失败。"))

        return "⚠️ 用法：/room status | /room tail [条数] | /room elect [force|silent] | /room lead <名字>"

    async def _handle_continue_command(self, msg: OfficialQQMessage) -> str:
        rcfg = self.config.room
        if not rcfg.enabled:
            return "ℹ️ 当前实例未启用宿主机共享房间，无待续杯的分派任务。"
        client = self._ensure_room_client()  # type: ignore[attr-defined]
        if client is None:
            return "⚠️ 共享房间客户端未初始化。"
        room_id = self._room_id_for_group(msg.group_openid) or (rcfg.default_room_id or "default")  # type: ignore[attr-defined]
        try:
            res = await client.control(room_id, "continue", member_id=self._room_member_id())  # type: ignore[attr-defined]
        except Exception as exc:
            return f"⚠️ 请求 RoomHub 续杯失败：{exc}"
        return str(res.get("message") or ("▶️ 已继续派发。" if res.get("ok") else "当前没有等待续杯的分派任务。"))

    async def _handle_quick_command(
        self,
        msg: OfficialQQMessage,
        *,
        session_key: str | None = None,
    ) -> str | None:
        raw = msg.text.strip()
        if not raw:
            return None
        is_group = bool(msg.chat_type == "group" and msg.group_openid)
        if is_group and not msg.is_mention_me and not raw.startswith("/"):
            return None
        sk = self._command_session_key(msg, session_key)
        parts = raw.split(None, 1)
        head = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        backend_lbl = self.acp.backend_display_name_for(sk)
        if head in ("/help", "help", "帮助"):
            sub_h = rest.strip().lower()
            if sub_h in ("admin", "all", "ops", "advanced", "高级", "管理", "运维"):
                return (
                    f"🛠️ MochiPaw（{backend_lbl}）高级与运维指令：\n"
                    "• /backend [agy|dsh|codex|default] — 查看或热切换 Agent 后端\n"
                    "• /effort [选项|default] — 调整推理深度\n"
                    "• /stream [on|off] — 开关私聊流式打字机回复\n"
                    "• /md [auto|native|image|text] — 切换 Markdown 渲染模式\n"
                    "• /autocompact [on|off|now] — 配置空闲自动压缩上下文\n"
                    "• /undo — 撤回最近一次 /new，恢复上一条对话上下文\n"
                    "• /version [agy|dsh|codex|cli] — 查看版本与上游更新\n"
                    "• /update [check|agy|dsh|codex|cli|force] — 热更新服务或外部 CLI（管理员）\n"
                    "• /restart [force] — 重启本服务（管理员）\n"
                    "• /status detail — 查看完整会话与连接诊断信息"
                )
            if self.acp.use_codex_for(sk):
                usage_line = "• /usage — 查看 Codex 额度与上下文占用\n"
            elif self.acp.supports_usage_cli_for(sk):
                usage_line = "• /usage — 查看 AGY 模型配额\n"
            else:
                usage_line = "• /usage — 查看当前会话上下文占用\n"
            local_cap = self.registry.combined_help_summaries()
            remote_caps = list(getattr(self, "_game_hub_help_summaries", []) or [])
            cap_parts = [p for p in ([local_cap] + remote_caps) if p]
            cap_summary = "、".join(dict.fromkeys(cap_parts)) or "对话并调用已启用的本地与外部工具"
            return (
                f"🐾 MochiPaw（{backend_lbl}）\n"
                f"直接发消息即可{cap_summary}。\n\n"
                "常用指令：\n"
                "• /model [序号|关键词|default] — 查看或切换模型\n"
                "• /status [detail] — 查看运行状态与挂机进度\n"
                "• /stop — 立即中止当前后台任务或推理\n"
                "• /compact — 压缩当前对话上下文\n"
                "• /new — 开启全新对话（误操作可发 /undo 撤回）\n"
                f"{usage_line}"
                + (
                    "• /room [status|tail N|elect|lead 名字] — 共享房间状态、记录与主控管理\n"
                    "• /continue — 续杯暂停的群聊协作轮次\n"
                    if self.config.room.enabled
                    else ""
                )
                + "\n更多运维与高级设置请发：/help admin"
            )
        if head == "/room":
            return await self._handle_room_command(msg, rest)
        if head in ("/continue", "/继续", "继续分派"):
            return await self._handle_continue_command(msg)
        if head in ("/backend", "/agent", "切换后端"):
            return await self._handle_backend_command(sk, rest)
        if head in ("/checkupdate", "/version", "/versions", "检查更新"):
            return await self._handle_check_updates_command(sk, rest)
        if head in ("/restart", "重启"):
            return await self._handle_restart_command(msg, rest)
        if head in ("/update", "更新服务"):
            return await self._handle_update_command(msg, rest, session_key=sk)
        if head in ("/model", "/models"):
            return await self._handle_model_command(sk, rest)
        if head == "/effort":
            return await self._handle_effort_command(sk, rest)
        if head in ("/autocompact", "/auto-compact", "/ac", "自动压缩"):
            return await self._handle_autocompact_command(sk, rest)
        if head in ("/stream", "/streaming"):
            arg_st = rest.strip().lower()
            if not arg_st:
                cur_on = "开启" if self.channel.effective_streaming_enabled else "关闭"
                sup = self.channel.stream_messages_supported
                sup_str = "已支持" if sup is True else ("平台未开放（已自动降级）" if sup is False else "待首次探测")
                return (
                    f"⚡ QQ 原生流式回复：当前{cur_on}（接口状态：{sup_str}）\n"
                    "发送 /stream on 开启打字机流式输出，发送 /stream off 改为整段回复。"
                )
            if arg_st in ("on", "1", "true", "开", "开启"):
                self.channel.set_streaming_enabled(True)
                return "✅ 已开启 QQ 流式回复。"
            if arg_st in ("off", "0", "false", "关", "关闭"):
                self.channel.set_streaming_enabled(False)
                return "✅ 已关闭 QQ 流式回复。"
            return "⚠️ 参数无效，请使用：/stream on 或 /stream off"
        if head in ("/md", "/markdown"):
            arg_md = rest.strip().lower()
            if not arg_md:
                nat = self.channel.native_markdown_supported
                nat_str = "已支持" if nat is True else ("平台未开放（已自动降级）" if nat is False else "待首次探测")
                return (
                    f"📝 当前 Markdown 渲染模式：{self.channel.effective_markdown_mode}（原生 msg_type=2：{nat_str}）\n"
                    "可选模式：\n"
                    "• /md auto — 优先原生 Markdown；无权限时富格式自动出高清卡片图，短句走美化纯文本\n"
                    "• /md native — 优先原生 Markdown，无权限退回美化纯文本\n"
                    "• /md image — 富格式（标题/表格/代码块）直接渲染成高清卡片图\n"
                    "• /md text — 全部转为去星号的美化纯文本"
                )
            if arg_md not in ("auto", "native", "image", "text"):
                return "⚠️ 不支持的模式，请使用：/md auto | native | image | text"
            self.channel.set_markdown_mode(arg_md)
            return f"✅ Markdown 渲染模式已切换为：{arg_md}"
        if head in ("/usage", "/credits"):
            return await self._handle_usage_command(sk, head)
        if head in ("/status", "状态"):
            detail_mode = rest.strip().lower() in ("detail", "full", "debug", "详情")
            active = self.task_manager.active_task()
            recent = self.task_manager.list_recent(limit=2)
            cur_model_raw = self.acp.effective_model(sk)
            cur_model = _format_model_slug_hint(cur_model_raw) if cur_model_raw else f"{backend_lbl} 默认"
            cur_effort = self.acp.effective_effort(sk) or "默认"
            persona_lbl = self.acp.active_persona_label(sk)
            ctx_usage = self.acp.get_context_usage(sk)
            g_client = self._ensure_game_client() if hasattr(self, "_ensure_game_client") else None  # type: ignore[attr-defined]
            gst: dict[str, Any] | None = None
            g_err = ""
            if g_client is not None:
                try:
                    gst = await asyncio.wait_for(g_client.status(), timeout=2.5)
                except Exception as exc:
                    g_err = type(exc).__name__

            if not detail_mode:
                effort_part = f"（{cur_effort}）" if cur_effort != "默认" else ""
                persona_part = f" · {persona_lbl}" if persona_lbl else ""
                scope_part = "（群聊）" if is_group else ""
                lines = [f"🤖 {backend_lbl} · {cur_model}{effort_part}{persona_part}{scope_part}"]
                if ctx_usage:
                    used, size = ctx_usage
                    pct = (used / size * 100.0) if size > 0 else 0.0
                    lines.append(f"📐 上下文：{used:,} / {size:,} tokens（{pct:.1f}%）")
                if active:
                    lines.append(f"⚙️ 后台任务：运行中 · {active.name}")
                elif g_client is not None:
                    if gst is not None:
                        g_active = gst.get("active_tasks") or []
                        g_recent = gst.get("recent_tasks") or []
                        if g_active:
                            first = g_active[0]
                            prog = (first.get("recent_progress") or [])[-1:]
                            prog_txt = f"（{prog[0]}）" if prog else ""
                            lines.append(f"🎮 共享游戏执行器: 在线 | 运行中：{first.get('name', '')}{prog_txt}")
                        else:
                            last_hint = ""
                            if g_recent:
                                gl = g_recent[0]
                                last_hint = f" · 上次：{gl.get('name', '')} ({gl.get('status', '')})"
                            lines.append(f"🎮 共享游戏执行器: 在线（空闲{last_hint}）")
                    else:
                        lines.append(f"🎮 共享游戏执行器: 离线或不可达（{g_err}）")
                else:
                    last_hint = f"（上次：{recent[0]['name']} · {recent[0]['status']}）" if recent else ""
                    lines.append(f"⚙️ 后台任务：空闲{last_hint}")
                if self.config.room.enabled and hasattr(self, "_ensure_room_client"):
                    r_client = self._ensure_room_client()  # type: ignore[attr-defined]
                    rid_st = self._room_id_for_group(msg.group_openid) or (self.config.room.default_room_id or "default")  # type: ignore[attr-defined]
                    if r_client is not None:
                        try:
                            rst = await asyncio.wait_for(r_client.status(rid_st), timeout=1.5)
                            rmembers = rst.get("members") if isinstance(rst.get("members"), list) else []
                            ronline = sum(1 for m in rmembers if isinstance(m, dict) and m.get("online"))
                            rlead = rst.get("lead_id")
                            rlead_disp = next(
                                (
                                    str(m.get("display_name") or m.get("member_id") or "")
                                    for m in rmembers
                                    if isinstance(m, dict) and m.get("member_id") == rlead
                                ),
                                str(rlead or "无"),
                            )
                            lines.append(f"🏠 群聊房间：{ronline}/{len(rmembers)} 在线 · 主控 {rlead_disp}")
                        except Exception:
                            pass
                lines.append("（发 /status detail 查看完整诊断信息）")
                return "\n".join(lines)

            # Detailed diagnostic view (/status detail)
            conv_id = self.acp.get_conversation_id(sk) or "（尚未创建）"
            keep_mode = "常驻热启动" if int(self.config.acp_bridge.idle_timeout_seconds) < 0 else f"空闲 {self.config.acp_bridge.idle_timeout_seconds}s 休眠"
            if self.acp.use_codex_for(sk):
                proto_label = "App Server 随时插话"
            else:
                proto_label = "ACP 随时插话" if self.acp.supports_steering_for(sk) else "ACP 顺序执行"
            warm = f"热进程在线（{proto_label} / {keep_mode}）" if self.acp.is_process_warm(sk) else f"待命（{proto_label} / {keep_mode}）"
            stream_lbl = "群聊不支持" if is_group else ("开启" if self.channel.effective_streaming_enabled else "关闭")
            scope_lbl = f"（群聊 {sk}）" if is_group else ""
            lines = [
                f"🧠 {backend_lbl} 会话{scope_lbl}: {warm} | ID={conv_id[:12]}",
                f"🤖 当前模型: {cur_model} | 推理深度: {cur_effort} | 流式: {stream_lbl} | Markdown: {self.channel.effective_markdown_mode}",
            ]
            if ctx_usage:
                used, size = ctx_usage
                pct = (used / size * 100.0) if size > 0 else 0.0
                lines.append(f"📐 上下文占用: {used:,} / {size:,} tokens ({pct:.1f}%)")
            ac_state = "开启" if self.is_auto_compact_enabled(sk) else "关闭"
            pending_ac = self._auto_compact_tasks.get(sk)
            if pending_ac is not None and not pending_ac.done():
                ac_state += "（已排期等待空闲）"
            lines.append(f"🧹 自动压缩: {ac_state}")
            if persona_lbl:
                lines.append(f"🎭 当前人设: {persona_lbl}")
            lines.append(
                f"🔄 自动回调计数: {self._auto_callback_counts.get(sk, 0)}/{self.config.acp_bridge.max_auto_callbacks}"
            )
            if active:
                lines.append(f"⚙️ 运行中任务: [{active.task_id}] {active.name} ({active.status.value})")
            else:
                lines.append("⚙️ 运行中任务: 无")
            if recent:
                last = recent[0]
                lines.append(f"🕘 最近任务: [{last['task_id']}] {last['name']} -> {last['status']}")
            if g_client is not None:
                if gst is not None:
                    g_active = gst.get("active_tasks") or []
                    g_locks = gst.get("active_locks") or {}
                    g_plugins = gst.get("plugins") or []
                    if g_active:
                        parts_a = []
                        for item in g_active[:3]:
                            tid = item.get("task_id", "")
                            tname = item.get("name", "")
                            lks = item.get("resource_locks") or []
                            prog = (item.get("recent_progress") or [])[-1:]
                            lk_txt = f" [锁:{','.join(lks)}]" if lks else ""
                            prog_txt = f" ({prog[0]})" if prog else ""
                            parts_a.append(f"[{tid}] {tname}{lk_txt}{prog_txt}")
                        lines.append("🎮 共享游戏执行器: 在线 | 运行中: " + "；".join(parts_a))
                    else:
                        p_str = ",".join(str(x) for x in g_plugins) or "无"
                        lines.append(f"🎮 共享游戏执行器: 在线（插件: {p_str} | 空闲）")
                    if g_locks and not g_active:
                        lines.append(f"🔒 资源锁: {g_locks}")
                    g_recent = gst.get("recent_tasks") or []
                    if g_recent and not recent:
                        glast = g_recent[0]
                        lines.append(f"🕘 最近游戏任务: [{glast.get('task_id')}] {glast.get('name')} -> {glast.get('status')}")
                else:
                    lines.append(f"🎮 共享游戏执行器: 离线或不可达（{g_err}）")
            return "\n".join(lines)
        if head in ("/stop", "停止"):
            self.cancel_pending_auto_compact(sk)
            rid = self._room_id_for_group(msg.group_openid) if is_group else None  # type: ignore[attr-defined]
            if rid:
                self._cancel_local_active_room_job(rid)  # type: ignore[attr-defined]
            aborted_acp = await self.acp.abort(sk)
            stopped_task, task_msg = await self.task_manager.cancel_task()
            self._auto_callback_counts[sk] = 0
            game_stopped_msg = ""
            stop_warnings: list[str] = []
            g_client = self._ensure_game_client() if hasattr(self, "_ensure_game_client") else None  # type: ignore[attr-defined]
            if g_client is not None:
                try:
                    gres = await g_client.stop_tasks(stop_all=True)
                    if gres.get("stopped"):
                        game_stopped_msg = str(gres.get("message") or "已中止共享游戏执行器后台任务。").strip()
                except Exception as exc:
                    logger.warning("GameHub /v1/tasks/stop failed during /stop: %s", exc)
                    stop_warnings.append(
                        f"⚠️ 共享游戏执行器未响应（{type(exc).__name__}），无法确认远程挂机任务是否已停止。"
                    )
            room_dropped = 0
            room_aborted = 0
            room_election_cancelled = False
            if is_group and rid:
                client = self._ensure_room_client()  # type: ignore[attr-defined]
                if client is not None:
                    try:
                        ctrl = await client.control(rid, "stop", member_id=self._room_member_id())  # type: ignore[attr-defined]
                        room_dropped = int(ctrl.get("dropped_jobs") or 0)
                        room_aborted = int(ctrl.get("aborted_jobs") or 0)
                        if ctrl.get("election_cancelled"):
                            room_election_cancelled = True
                    except Exception as exc:
                        logger.warning("RoomHub stop control failed during /stop (room=%s): %s", rid, exc)
                        stop_warnings.append(
                            f"⚠️ 共享房间服务未响应（{type(exc).__name__}），无法确认群聊队列是否已清空。"
                        )
            parts_msg = []
            if stopped_task:
                parts_msg.append(task_msg)
            if game_stopped_msg:
                parts_msg.append(game_stopped_msg)
            if aborted_acp:
                parts_msg.append("已中止当前运行中的对话轮次。")
            if room_aborted > 0 and (not aborted_acp or room_aborted > 1):
                parts_msg.append(f"已中止共享房间 {room_aborted} 个进行中任务。")
            if room_dropped > 0:
                parts_msg.append(f"已清空共享房间 {room_dropped} 条待派发任务。")
            if room_election_cancelled:
                parts_msg.append("已取消正在进行的后台主控选举。")
            if not parts_msg and not stop_warnings:
                parts_msg.append("当前没有正在运行的后台任务或推理轮次。")
            lines_stop: list[str] = []
            if parts_msg:
                lines_stop.append("⏹️ " + " ".join(parts_msg))
            lines_stop.extend(stop_warnings)
            return "\n".join(lines_stop)
        if head in ("/new", "/reset", "新对话"):
            self.cancel_pending_auto_compact(sk)
            archived = await self.acp.reset(sk)
            self._auto_callback_counts[sk] = 0
            undo_hint = "（误操作可发 /undo 撤回）" if archived else ""
            if is_group:
                return f"✨ 已开启全新群聊 {backend_lbl} 对话。{undo_hint}"
            return f"✨ 已开启全新 {backend_lbl} 对话。{undo_hint}"
        if head in ("/undo", "/restore", "撤销新对话"):
            self.cancel_pending_auto_compact(sk)
            ok, info = await self.acp.restore_previous_session(sk)
            if not ok:
                return f"⚠️ {info}"
            self._auto_callback_counts[sk] = 0
            return f"↩️ 已撤回 /new，恢复上一条 {backend_lbl} 对话上下文。"
        return None
