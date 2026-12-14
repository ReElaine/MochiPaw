from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

StepCallback = Callable[[dict[str, Any]], Awaitable[None]]
TextCallback = Callable[[str, str], Awaitable[None]]

CODEX_DESKTOP_IPC_ENV_KEYS = frozenset(
    {
        "CODEX_APP_RUNTIME_CLI_PATH",
        "CODEX_APP_TOOLS_PIPE_PATH",
        "CODEX_WINDOWS_REGISTERED_CORE",
        "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY",
    }
)


def _query_windows_codex_packages() -> list[str]:
    """Query installed `OpenAI.Codex` MSIX package InstallLocation paths on Windows."""
    if os.name != "nt":
        return []
    system_root = os.environ.get("SystemRoot", "")
    if not system_root or not os.path.isabs(system_root):
        return []
    ps_exe = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if not ps_exe.is_file():
        return []
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [
                str(ps_exe),
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 8 -ExpandProperty InstallLocation",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            creationflags=creationflags,
        )
    except Exception as exc:
        logger.debug("Get-AppxPackage OpenAI.Codex probe failed: %s", exc)
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    out: list[str] = []
    for line in proc.stdout.splitlines():
        cleaned = line.strip()
        if cleaned and os.path.isabs(cleaned) and not any(ord(ch) < 32 for ch in cleaned):
            out.append(cleaned)
        if len(out) >= 8:
            break
    return out


def resolve_codex_binary(configured: str = "codex") -> str:
    """Resolve the official Codex CLI executable across explicit path, PATH, Desktop App, MSIX, and npm."""
    raw = (configured or "codex").strip() or "codex"
    raw_path = Path(raw)
    if raw_path.is_file():
        return str(raw_path.resolve())

    found = shutil.which(raw)
    if found:
        if os.name == "nt" and found.lower().endswith(".ps1"):
            for suffix in (".cmd", ".exe", ".bat"):
                sib = Path(found).with_suffix(suffix)
                if sib.is_file():
                    return str(sib.resolve())
        else:
            return str(Path(found).resolve()) if Path(found).is_file() else found

    if os.name == "nt" and raw.lower() in ("codex", "codex.exe"):
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        if local_app_data and os.path.isabs(local_app_data):
            desktop_bin = Path(local_app_data) / "OpenAI" / "Codex" / "bin" / "codex.exe"
            if desktop_bin.is_file():
                return str(desktop_bin.resolve())

        for pkg_root in _query_windows_codex_packages():
            msix_exe = Path(pkg_root) / "app" / "resources" / "codex.exe"
            if msix_exe.is_file():
                return str(msix_exe.resolve())

        appdata = os.environ.get("APPDATA", "")
        if appdata and os.path.isabs(appdata):
            for name in ("codex.cmd", "codex.exe", "codex.bat"):
                cand = Path(appdata) / "npm" / name
                if cand.is_file():
                    return str(cand.resolve())

    if found:
        return found
    return raw


def resolve_codex_base_command(configured: str = "codex") -> list[str]:
    """Resolve base Codex launch argv, unwrapping Windows npm `.cmd` shims to `[node.exe, entry.js]` when possible."""
    resolved = resolve_codex_binary(configured)
    resolved_path = Path(resolved)
    if os.name == "nt" and resolved_path.suffix.lower() in (".cmd", ".bat"):
        pkg_root = resolved_path.parent / "node_modules" / "@openai" / "codex"
        for rel in (("bin", "codex.js"), ("dist", "codex.js"), ("lib", "codex.js")):
            entry_js = pkg_root.joinpath(*rel)
            if entry_js.is_file():
                sibling_node = resolved_path.parent / "node.exe"
                node_exe = str(sibling_node) if sibling_node.is_file() else (shutil.which("node") or "")
                if node_exe:
                    return [node_exe, str(entry_js)]
        return ["cmd.exe", "/c", resolved]
    return [resolved]


def detect_codex_install_kind(exe_path: str) -> str:
    """Classify resolved Codex executable as `msix`, `desktop`, `npm`, or `binary`."""
    low = (exe_path or "").strip().lower()
    if not low:
        return "binary"
    if "windowsapps" in low:
        return "msix"
    if "openai\\codex\\bin" in low or "openai/codex/bin" in low:
        return "desktop"
    if "node_modules" in low or "\\npm\\" in low or "/npm/" in low or low.endswith((".cmd", ".bat")):
        return "npm"
    return "binary"


def build_codex_subprocess_env(
    proxy_url: str = "auto",
    *,
    mcp_token: str = "",
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build subprocess environment for `codex app-server`, stripping desktop IPC vars and attaching MCP token."""
    from mochipaw.bridge.acp_runner import build_subprocess_env

    env = build_subprocess_env(proxy_url=proxy_url, base_env=base_env)
    for k in list(env.keys()):
        if k.upper() in CODEX_DESKTOP_IPC_ENV_KEYS:
            env.pop(k, None)
    token = (mcp_token or "").strip()
    if token:
        env["MOCHIPAW_MCP_TOKEN"] = token
    return env


def build_codex_app_server_command(
    base_cmd: list[str],
    *,
    mcp_url: str = "",
    mcp_token: str = "",
    approval_policy: str = "never",
) -> list[str]:
    """Build `codex app-server --listen stdio://` command preserving existing `~/.codex/config.toml` MCP servers."""
    cmd = [*base_cmd, "app-server", "--listen", "stdio://"]
    policy = (approval_policy or "").strip()
    if policy:
        cmd.extend(["-c", f"approval_policy={json.dumps(policy)}"])

    url = (mcp_url or "").strip()
    if url:
        # Use dotted TOML overrides exclusively so user-configured MCP servers remain intact.
        cmd.extend(
            [
                "-c",
                f"mcp_servers.mochipaw.url={json.dumps(url)}",
                "-c",
                "mcp_servers.mochipaw.enabled=true",
                "-c",
                "mcp_servers.mochipaw.startup_timeout_sec=30",
                "-c",
                "mcp_servers.mochipaw.tool_timeout_sec=120",
            ]
        )
        if (mcp_token or "").strip():
            cmd.extend(["-c", 'mcp_servers.mochipaw.bearer_token_env_var="MOCHIPAW_MCP_TOKEN"'])
    return cmd


def parse_codex_models_catalog(
    raw_items: list[dict[str, Any]],
) -> tuple[list[tuple[str, str]], dict[str, list[tuple[str, str]]], str]:
    """Parse `model/list` items into `(models, efforts_by_model, default_model)`."""
    models: list[tuple[str, str]] = []
    efforts_by_model: dict[str, list[tuple[str, str]]] = {}
    seen: set[str] = set()
    default_model = ""

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("model") or item.get("id") or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        display = str(item.get("displayName") or mid).strip() or mid
        models.append((mid, display))
        if item.get("isDefault") is True and not default_model:
            default_model = mid

        raw_efforts = item.get("supportedReasoningEfforts") or []
        parsed_efforts: list[tuple[str, str]] = []
        seen_eff: set[str] = set()
        if isinstance(raw_efforts, list):
            for entry in raw_efforts:
                if isinstance(entry, dict):
                    eid = str(entry.get("reasoningEffort") or entry.get("effort") or "").strip()
                elif isinstance(entry, str):
                    eid = entry.strip()
                else:
                    eid = ""
                if eid and eid not in seen_eff:
                    seen_eff.add(eid)
                    parsed_efforts.append((eid, eid))
        if parsed_efforts:
            efforts_by_model[mid] = parsed_efforts

    return models, efforts_by_model, default_model


def parse_codex_account_usage(
    account_result: dict[str, Any] | None,
    limits_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse Codex `account/read` and `account/rateLimits/read` responses into structured usage info."""
    acc_res = account_result if isinstance(account_result, dict) else {}
    lim_res = limits_result if isinstance(limits_result, dict) else {}
    account = acc_res.get("account") if isinstance(acc_res.get("account"), dict) else {}
    acc_type = str(account.get("type") or "").strip()
    plan_type = str(account.get("planType") or "").strip()

    if not acc_type:
        requires_auth = acc_res.get("requiresOpenaiAuth")
        if requires_auth is False:
            return {
                "status": "unsupported",
                "billing": "unknown",
                "plan": plan_type,
                "limits": [],
                "balances": [],
                "note": "当前 Codex 连接未使用 OpenAI 账户认证。",
            }
        return {
            "status": "signed-out",
            "billing": "unknown",
            "plan": plan_type,
            "limits": [],
            "balances": [],
            "note": "未检测到已登录的 Codex 账户，请先在宿主机完成 `codex login`。",
        }

    if acc_type == "apiKey":
        return {
            "status": "unsupported",
            "billing": "api",
            "plan": plan_type,
            "limits": [],
            "balances": [],
            "note": "当前 Codex 使用 API Key 模式，原生接口不提供现金余额查询。",
        }

    if acc_type != "chatgpt":
        return {
            "status": "unsupported",
            "billing": "unknown",
            "plan": plan_type,
            "limits": [],
            "balances": [],
            "note": f"暂不支持的 Codex 账户类型：{acc_type}",
        }

    buckets = lim_res.get("rateLimitsByLimitId")
    if isinstance(buckets, dict) and buckets:
        rows = list(buckets.items())[:16]
    elif isinstance(lim_res.get("rateLimits"), dict):
        rows = [("codex", lim_res["rateLimits"])]
    else:
        rows = []

    limits: list[dict[str, Any]] = []
    balances: list[dict[str, str]] = []
    notes: list[str] = []

    for limit_id, raw_bucket in rows:
        if not isinstance(raw_bucket, dict):
            continue
        lid = str(raw_bucket.get("limitName") or raw_bucket.get("limitId") or limit_id).strip() or "codex"
        for key, win_label in (("primary", "主窗口"), ("secondary", "次窗口")):
            win = raw_bucket.get(key)
            if not isinstance(win, dict):
                continue
            used_pct = win.get("usedPercent")
            if not isinstance(used_pct, (int, float)):
                continue
            mins = win.get("windowDurationMins")
            resets_at = win.get("resetsAt")
            limits.append(
                {
                    "id": lid,
                    "window_kind": win_label,
                    "used_percent": float(used_pct),
                    "window_minutes": int(mins) if isinstance(mins, (int, float)) else None,
                    "resets_at": int(resets_at) if isinstance(resets_at, (int, float)) else None,
                }
            )

        credits = raw_bucket.get("credits")
        if isinstance(credits, dict):
            if credits.get("unlimited") is True:
                notes.append("额外点数：不限量（订阅窗口仍单独计算）")
            elif credits.get("hasCredits") is True and credits.get("balance") is not None:
                balances.append({"id": lid, "amount": str(credits["balance"])})

    note = "；".join(dict.fromkeys(notes))
    if not limits and not balances and not note:
        note = "原生接口未返回额度明细（不代表额度为零）。"

    return {
        "status": "ready",
        "billing": "subscription",
        "plan": plan_type,
        "limits": limits,
        "balances": balances,
        "note": note,
    }


def _format_window_duration(minutes: int | None) -> str:
    if not minutes or minutes <= 0:
        return ""
    if minutes % 10080 == 0:
        weeks = minutes // 10080
        return "7天" if weeks == 1 else f"{weeks * 7}天"
    if minutes % 1440 == 0:
        days = minutes // 1440
        return f"{days}天"
    if minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours}小时"
    return f"{minutes}分钟"


def format_codex_usage_summary(
    usage: dict[str, Any],
    *,
    context_usage: tuple[int, int] | None = None,
) -> str:
    """Format parsed Codex account usage + optional thread token usage for QQ display."""
    status = str(usage.get("status") or "unknown")
    plan = str(usage.get("plan") or "").strip()
    note = str(usage.get("note") or "").strip()

    lines: list[str] = []
    if status == "ready":
        plan_suffix = f"（ChatGPT {plan}）" if plan else "（ChatGPT 订阅）"
        lines.append(f"📊 Codex 订阅配额{plan_suffix}：")
        for row in usage.get("limits") or []:
            used = float(row.get("used_percent") or 0.0)
            remaining = max(0.0, 100.0 - used)
            win_kind = str(row.get("window_kind") or "窗口")
            dur = _format_window_duration(row.get("window_minutes"))
            dur_txt = f" ({dur})" if dur else ""
            lid = str(row.get("id") or "codex")
            prefix = f"{lid} · " if lid.lower() not in ("codex", "") else ""

            reset_txt = ""
            resets_at = row.get("resets_at")
            if isinstance(resets_at, (int, float)) and resets_at > 0:
                try:
                    dt = datetime.fromtimestamp(float(resets_at))
                    reset_txt = f"，重置: {dt.strftime('%m-%d %H:%M')}"
                except Exception:
                    pass
            used_str = f"{used:.0f}%" if used.is_integer() else f"{used:.1f}%"
            rem_str = f"{remaining:.0f}%" if remaining.is_integer() else f"{remaining:.1f}%"
            lines.append(f"• {prefix}{win_kind}{dur_txt}: 剩余 {rem_str}（已用 {used_str}{reset_txt}）")

        for bal in usage.get("balances") or []:
            lines.append(f"• {bal.get('id', 'codex')} 额外点数余额: {bal.get('amount', '0')} credits")

        if note:
            lines.append(f"ℹ️ {note}")
    else:
        lines.append(f"ℹ️ {note or '暂无法查询 Codex 账户配额。'}")

    if context_usage:
        used_tok, window_tok = context_usage
        if window_tok > 0:
            pct = used_tok / window_tok * 100.0
            lines.append(f"📐 当前会话上下文占用：{used_tok:,} / {window_tok:,} tokens（{pct:.1f}%）")
        elif used_tok > 0:
            lines.append(f"📐 当前会话已用上下文：{used_tok:,} tokens")

    return "\n".join(lines)


@dataclass
class _CodexCallerHandle:
    on_step: StepCallback | None = None
    on_text: TextCallback | None = None
    text_parts: list[str] = field(default_factory=list)
    tool_names: list[str] = field(default_factory=list)
    final_answer: str = ""
    superseded: bool = False
    done_event: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _CodexTurnState:
    current_handle: _CodexCallerHandle
    turn_id: str = ""
    started_event: asyncio.Event = field(default_factory=asyncio.Event)
    item_streamed: dict[str, int] = field(default_factory=dict)
    saw_tool_since_last_text: bool = False
    final_status: str = ""
    error_message: str = ""
    last_activity_at: float = field(default_factory=time.monotonic)
    activity_event: asyncio.Event = field(default_factory=asyncio.Event)

    def touch(self) -> None:
        self.last_activity_at = time.monotonic()
        self.activity_event.set()


def _format_timeout_seconds(seconds: float) -> str:
    return f"{seconds:.1f}s" if seconds < 10.0 else f"{seconds:.0f}s"


async def wait_with_activity(
    waitable: Awaitable[Any] | asyncio.Future[Any],
    *,
    get_last_activity: Callable[[], float],
    activity_event: asyncio.Event,
    idle_timeout: float,
    max_wall_timeout: float = 0.0,
    started: float | None = None,
    label: str = "Agent",
) -> Any:
    """Await `waitable` while refreshing the idle timeout whenever `activity_event` fires."""
    fut = asyncio.ensure_future(waitable)
    started_ts = time.monotonic() if started is None else started
    eff_idle = max(0.05, float(idle_timeout))
    raw_wall = float(max_wall_timeout)
    eff_wall = max(raw_wall, eff_idle) if raw_wall > 0 else 0.0

    while not fut.done():
        activity_event.clear()
        if fut.done():
            break
        now = time.monotonic()
        idle_rem = eff_idle - (now - get_last_activity())
        if idle_rem <= 0:
            raise asyncio.TimeoutError(f"{label} 已超过 {_format_timeout_seconds(eff_idle)} 无新进展（空闲超时）")

        slice_s = idle_rem
        if eff_wall > 0:
            wall_rem = eff_wall - (now - started_ts)
            if wall_rem <= 0:
                raise asyncio.TimeoutError(f"{label} 单轮总耗时已超过上限 {_format_timeout_seconds(eff_wall)}")
            slice_s = min(slice_s, wall_rem)

        act_task = asyncio.create_task(activity_event.wait(), name="bridge:activity_wait")
        try:
            await asyncio.wait({fut, act_task}, timeout=slice_s, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not act_task.done():
                act_task.cancel()
                try:
                    await act_task
                except asyncio.CancelledError:
                    pass

    return fut.result()


class _LiveCodexAppServerProcess:
    """Persistent stdio JSON-RPC client for official `codex app-server --listen stdio://`."""

    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        *,
        auto_approve_all: bool = False,
    ) -> None:
        self.proc = proc
        self.backend: str = "codex"
        self.auto_approve_all = bool(auto_approve_all)
        self.conversation_id: str = ""
        self.persona_key: str = ""
        self.available_models: list[tuple[str, str]] = []
        self.efforts_by_model: dict[str, list[tuple[str, str]]] = {}
        self.available_efforts: list[tuple[str, str]] = []
        self.default_model: str = ""
        self.current_model: str = ""
        self.current_effort: str = ""
        self.context_usage: tuple[int, int] | None = None
        self.config_warnings: list[str] = []
        self.user_agent: str = ""
        self.stderr_tail: list[str] = []
        self.idle_timer: asyncio.Task[None] | None = None
        self.last_used_at: float = time.monotonic()

        self.idle_event: asyncio.Event = asyncio.Event()
        self.idle_event.set()
        self.active_turn: _CodexTurnState | None = None

        self._next_rpc_id: int = 1
        self._pending_rpc: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._compact_waiter: asyncio.Future[None] | None = None
        self._write_lock: asyncio.Lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._stderr_task: asyncio.Task[None] = asyncio.create_task(
            self._drain_stderr(),
            name="codex:app_server_stderr",
        )
        self._reader_task: asyncio.Task[None] = asyncio.create_task(
            self._read_stdout(),
            name="codex:app_server_stdout",
        )

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None and not self._reader_task.done()

    def alloc_rpc_id(self) -> int:
        rid = self._next_rpc_id
        self._next_rpc_id += 1
        return rid

    async def _drain_stderr(self) -> None:
        if self.proc.stderr is None:
            return
        try:
            while True:
                raw = await self.proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    self.stderr_tail.append(line)
                    if len(self.stderr_tail) > 25:
                        self.stderr_tail = self.stderr_tail[-25:]
                    logger.debug("[codex stderr] %s", line)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def send_raw(self, payload: dict[str, Any]) -> None:
        if self.proc.stdin is None or self.proc.stdin.is_closing():
            raise RuntimeError("codex app-server stdin pipe is unavailable.")
        raw = (json.dumps(payload, ensure_ascii=True) + "\n").encode("utf-8")
        async with self._write_lock:
            self.proc.stdin.write(raw)
            await self.proc.stdin.drain()

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"method": method}
        if params is not None:
            msg["params"] = params
        await self.send_raw(msg)

    async def rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        rpc_id: int | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        rid = rpc_id if rpc_id is not None else self.alloc_rpc_id()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_rpc[rid] = fut
        try:
            payload: dict[str, Any] = {"id": rid, "method": method}
            if params is not None:
                payload["params"] = params
            await self.send_raw(payload)
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending_rpc.pop(rid, None)

    def _spawn_bg(self, coro: Awaitable[Any], name: str) -> None:
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _handle_server_request(self, obj: dict[str, Any]) -> None:
        req_id = obj.get("id")
        method = str(obj.get("method") or "")
        params = obj.get("params") if isinstance(obj.get("params"), dict) else {}

        try:
            if method == "mcpServer/elicitation/request":
                server_name = str(params.get("serverName") or "").strip().lower()
                if server_name == "mochipaw" or self.auto_approve_all:
                    logger.info("Auto-accepting Codex MCP elicitation for server=%r.", server_name)
                    await self.send_raw({"id": req_id, "result": {"action": "accept"}})
                else:
                    logger.info("Declining Codex MCP elicitation for server=%r.", server_name)
                    await self.send_raw({"id": req_id, "result": {"action": "decline"}})
                return

            if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
                decision = "accept" if self.auto_approve_all else "decline"
                logger.info("Responding %r to Codex %s.", decision, method)
                await self.send_raw({"id": req_id, "result": {"decision": decision}})
                return

            if method == "item/permissions/requestApproval":
                if self.auto_approve_all:
                    granted = params.get("permissions") if isinstance(params.get("permissions"), dict) else {}
                    await self.send_raw({"id": req_id, "result": {"permissions": granted, "scope": "turn"}})
                    return

            await self.send_raw(
                {
                    "id": req_id,
                    "error": {
                        "code": -32601,
                        "message": f"MochiPaw does not grant unsolicited interactive requests ({method})",
                    },
                }
            )
        except Exception as exc:
            logger.debug("Failed replying to Codex server request %s: %s", method, exc)

    def _emit_step(self, handle: _CodexCallerHandle, tool_name: str, status: str | None = None) -> None:
        if not tool_name:
            return
        if self.active_turn is not None and self.active_turn.current_handle is handle:
            self.active_turn.touch()
        if tool_name not in handle.tool_names:
            handle.tool_names.append(tool_name)
        if handle.on_step is not None and not handle.superseded:
            payload = {"step_type": "tool", "tool_name": tool_name, "status": status}

            async def _run_step(cb: StepCallback, data: dict[str, Any]) -> None:
                try:
                    await cb(data)
                except Exception as exc:
                    logger.debug("Codex on_step callback error: %s", exc)

            self._spawn_bg(_run_step(handle.on_step, payload), name="codex:step_cb")

    def _emit_text(self, turn: _CodexTurnState, handle: _CodexCallerHandle, delta: str) -> None:
        if not delta:
            return
        turn.touch()
        if (
            turn.saw_tool_since_last_text
            and handle.text_parts
            and not handle.text_parts[-1].endswith("\n")
            and not delta.startswith("\n")
        ):
            handle.text_parts.append("\n\n")
        turn.saw_tool_since_last_text = False
        handle.text_parts.append(delta)
        if handle.on_text is not None and not handle.superseded:
            full_so_far = "".join(handle.text_parts)

            async def _run_text(cb: TextCallback, d: str, full: str) -> None:
                try:
                    await cb(d, full)
                except Exception as exc:
                    logger.debug("Codex on_text callback error: %s", exc)

            self._spawn_bg(_run_text(handle.on_text, delta, full_so_far), name="codex:text_cb")

    def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method == "configWarning":
            summary = str(params.get("summary") or "").strip()
            details = str(params.get("details") or "").strip()
            warn = details or summary
            if warn:
                if warn not in self.config_warnings:
                    self.config_warnings.append(warn)
                logger.warning("Codex configWarning: %s", warn)
            return

        if method == "thread/compacted":
            if self._compact_waiter is not None and not self._compact_waiter.done():
                self._compact_waiter.set_result(None)
            return

        if method == "thread/tokenUsage/updated":
            if self.active_turn is not None:
                self.active_turn.touch()
            tu = params.get("tokenUsage")
            if isinstance(tu, dict):
                win = tu.get("modelContextWindow")
                last_b = tu.get("last") if isinstance(tu.get("last"), dict) else {}
                total_b = tu.get("total") if isinstance(tu.get("total"), dict) else {}
                used = last_b.get("totalTokens")
                if not isinstance(used, (int, float)) or used <= 0:
                    used = total_b.get("totalTokens")
                if isinstance(used, (int, float)) and isinstance(win, (int, float)) and win > 0:
                    self.context_usage = (int(used), int(win))
            return

        turn = self.active_turn
        if turn is None:
            return
        turn_thread_id = str(params.get("threadId") or "").strip()
        if turn_thread_id and self.conversation_id and turn_thread_id != self.conversation_id:
            return
        handle = turn.current_handle

        if method == "turn/started":
            turn.touch()
            turn_obj = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            tid = str(turn_obj.get("id") or params.get("turnId") or "").strip()
            if tid and not turn.turn_id:
                turn.turn_id = tid
                turn.started_event.set()
            return

        if method == "item/agentMessage/delta":
            item_id = str(params.get("itemId") or "__default__").strip() or "__default__"
            delta = params.get("delta")
            if isinstance(delta, str) and delta:
                turn.item_streamed[item_id] = turn.item_streamed.get(item_id, 0) + len(delta)
                self._emit_text(turn, handle, delta)
            return

        if method in ("item/started", "item/completed"):
            turn.touch()
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            itype = str(item.get("type") or "").strip()

            if itype == "mcpToolCall":
                if handle.text_parts:
                    turn.saw_tool_since_last_text = True
                srv = str(item.get("server") or "").strip()
                tname = str(item.get("tool") or "").strip()
                display = tname if (srv == "mochipaw" or not srv) else f"{srv}:{tname}"
                self._emit_step(handle, display or "mcpToolCall", status=str(item.get("status") or ""))
                return

            if itype == "commandExecution":
                if handle.text_parts:
                    turn.saw_tool_since_last_text = True
                self._emit_step(handle, "shell", status=str(item.get("status") or ""))
                return

            if itype == "fileChange":
                if handle.text_parts:
                    turn.saw_tool_since_last_text = True
                self._emit_step(handle, "file_change", status=str(item.get("status") or ""))
                return

            if method == "item/completed" and itype == "agentMessage":
                item_id = str(item.get("id") or "__default__").strip() or "__default__"
                full_item_text = item.get("text")
                if isinstance(full_item_text, str):
                    already = turn.item_streamed.get(item_id, 0)
                    if already <= len(full_item_text):
                        suffix = full_item_text[already:]
                        if suffix:
                            turn.item_streamed[item_id] = len(full_item_text)
                            self._emit_text(turn, handle, suffix)
                    else:
                        turn.item_streamed[item_id] = len(full_item_text)
                        if not handle.text_parts and full_item_text:
                            self._emit_text(turn, handle, full_item_text)
                    if item.get("phase") == "final_answer" and full_item_text.strip():
                        handle.final_answer = full_item_text.strip()
                return

        if method == "turn/completed":
            turn_obj = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            tid = str(turn_obj.get("id") or params.get("turnId") or "").strip()
            if turn.turn_id and tid and tid != turn.turn_id:
                return
            status = str(turn_obj.get("status") or "completed").strip().lower()
            err_obj = turn_obj.get("error") if isinstance(turn_obj.get("error"), dict) else {}
            err_msg = str(err_obj.get("message") or "").strip()
            turn.final_status = status
            if err_msg:
                turn.error_message = err_msg
            if self._compact_waiter is not None and not self._compact_waiter.done():
                self._compact_waiter.set_result(None)
            handle.done_event.set()
            return

        if method == "error" and params.get("willRetry") is not True:
            err_obj = params.get("error") if isinstance(params.get("error"), dict) else {}
            err_msg = str(err_obj.get("message") or params.get("message") or "Codex error").strip()
            turn.final_status = "failed"
            turn.error_message = err_msg
            handle.done_event.set()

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
                    logger.debug("[codex non-json stdout] %s", line[:200])
                    continue
                if not isinstance(obj, dict):
                    continue

                if "id" in obj and "method" not in obj:
                    rid = obj.get("id")
                    fut = self._pending_rpc.get(rid)
                    if fut is not None and not fut.done():
                        fut.set_result(obj)
                elif "id" in obj and "method" in obj:
                    self._spawn_bg(self._handle_server_request(obj), name="codex:srv_req")
                elif isinstance(obj.get("method"), str):
                    params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
                    self._handle_notification(obj["method"], params)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("Codex stdout reader exited with error: %s", exc)
        finally:
            stderr_hint = " | ".join(self.stderr_tail[-5:])
            err = RuntimeError(f"codex app-server exited unexpectedly (code={self.proc.returncode}): {stderr_hint}")
            for fut in list(self._pending_rpc.values()):
                if not fut.done():
                    fut.set_exception(err)
            self._pending_rpc.clear()
            if self._compact_waiter is not None and not self._compact_waiter.done():
                self._compact_waiter.set_exception(err)
            if self.active_turn is not None:
                if not self.active_turn.final_status:
                    self.active_turn.final_status = "failed"
                    self.active_turn.error_message = str(err)
                self.active_turn.started_event.set()
                self.active_turn.current_handle.done_event.set()
                self.active_turn = None
            self.idle_event.set()

    async def initialize(self, client_version: str = "0.2.0") -> dict[str, Any]:
        resp = await self.rpc(
            "initialize",
            {
                "clientInfo": {"name": "mochipaw", "version": client_version},
                "capabilities": {"experimentalApi": True},
            },
            timeout=30.0,
        )
        if "error" in resp:
            raise RuntimeError(f"Codex initialize failed: {resp['error']}")
        res = resp.get("result") if isinstance(resp.get("result"), dict) else {}
        self.user_agent = str(res.get("userAgent") or "").strip()
        await self.notify("initialized", {})
        return res

    async def fetch_models(self) -> tuple[list[tuple[str, str]], dict[str, list[tuple[str, str]]], str]:
        raw_items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(4):
            params: dict[str, Any] = {"limit": 64, "includeHidden": False}
            if cursor:
                params["cursor"] = cursor
            resp = await self.rpc("model/list", params, timeout=20.0)
            if "error" in resp:
                raise RuntimeError(f"Codex model/list failed: {resp['error']}")
            res = resp.get("result") if isinstance(resp.get("result"), dict) else {}
            data = res.get("data")
            if isinstance(data, list):
                raw_items.extend(row for row in data if isinstance(row, dict))
            next_cursor = res.get("nextCursor")
            if not next_cursor or next_cursor == cursor:
                break
            cursor = str(next_cursor)

        models, efforts_by_model, default_model = parse_codex_models_catalog(raw_items)
        self.available_models = list(models)
        self.efforts_by_model = {k: list(v) for k, v in efforts_by_model.items()}
        if default_model:
            self.default_model = default_model
        elif models and not self.default_model:
            self.default_model = models[0][0]
        target_model = self.current_model or self.default_model or (models[0][0] if models else "")
        if target_model and target_model in self.efforts_by_model:
            self.available_efforts = list(self.efforts_by_model[target_model])
        return models, efforts_by_model, self.default_model

    async def fetch_account_usage(self) -> dict[str, Any]:
        acc_resp = await self.rpc("account/read", {"refreshToken": False}, timeout=15.0)
        if "error" in acc_resp:
            raise RuntimeError(f"Codex account/read failed: {acc_resp['error']}")
        acc_res = acc_resp.get("result") if isinstance(acc_resp.get("result"), dict) else {}
        account = acc_res.get("account") if isinstance(acc_res.get("account"), dict) else {}
        lim_res: dict[str, Any] = {}
        if str(account.get("type") or "").strip() == "chatgpt":
            lim_resp = await self.rpc("account/rateLimits/read", {}, timeout=15.0)
            if "error" not in lim_resp and isinstance(lim_resp.get("result"), dict):
                lim_res = lim_resp["result"]
        return parse_codex_account_usage(acc_res, lim_res)

    async def start_or_resume_thread(
        self,
        *,
        cwd: str,
        saved_thread_id: str = "",
        model: str = "",
        approval_policy: str = "never",
        sandbox_mode: str = "workspace-write",
        developer_instructions: str = "",
    ) -> str:
        base_params: dict[str, Any] = {
            "cwd": cwd,
            "approvalPolicy": approval_policy or "never",
            "sandbox": sandbox_mode or "workspace-write",
        }
        if model:
            base_params["model"] = model
        if developer_instructions:
            base_params["developerInstructions"] = developer_instructions

        if saved_thread_id:
            resume_params = {"threadId": saved_thread_id, "excludeTurns": True, **base_params}
            res_try = await self.rpc("thread/resume", resume_params, timeout=45.0)
            if "error" not in res_try and isinstance(res_try.get("result"), dict):
                thread = res_try["result"].get("thread") or {}
                tid = str((thread.get("id") if isinstance(thread, dict) else "") or saved_thread_id).strip()
                if tid:
                    self.conversation_id = tid
                    return tid
            logger.warning("Codex thread/resume failed (%s); creating a fresh thread.", res_try.get("error"))

        start_resp = await self.rpc("thread/start", base_params, timeout=45.0)
        if "error" in start_resp:
            warn_hint = f" (configWarning: {'; '.join(self.config_warnings)})" if self.config_warnings else ""
            raise RuntimeError(f"Codex thread/start failed: {start_resp['error']}{warn_hint}")
        res_body = start_resp.get("result") if isinstance(start_resp.get("result"), dict) else {}
        thread = res_body.get("thread") if isinstance(res_body.get("thread"), dict) else {}
        tid = str(thread.get("id") or "").strip()
        if not tid:
            raise RuntimeError(f"Codex thread/start response missing thread.id: {res_body}")
        self.conversation_id = tid
        return tid

    @staticmethod
    def _build_turn_sandbox_policy(sandbox_mode: str, cwd: str) -> dict[str, Any]:
        mode = (sandbox_mode or "workspace-write").strip().lower()
        if mode == "danger-full-access":
            return {"type": "dangerFullAccess"}
        if mode == "read-only":
            return {"type": "readOnly", "networkAccess": True}
        return {
            "type": "workspaceWrite",
            "writableRoots": [cwd],
            "networkAccess": True,
        }

    async def _finalize_caller_handle(
        self,
        handle: _CodexCallerHandle,
        turn: _CodexTurnState,
        started: float,
    ) -> dict[str, Any]:
        duration = time.monotonic() - started
        if handle.superseded:
            return {
                "conversation_id": self.conversation_id,
                "status": "SUPERSEDED",
                "response": "",
                "error": "",
                "duration_seconds": duration,
                "num_turns": 0,
                "tool_names": list(handle.tool_names),
                "superseded": True,
                "cancelled": False,
            }
        final_text = (handle.final_answer or "".join(handle.text_parts)).strip()
        st = (turn.final_status or "completed").lower()
        if st == "interrupted":
            return {
                "conversation_id": self.conversation_id,
                "status": "CANCELLED",
                "response": final_text,
                "error": "",
                "duration_seconds": duration,
                "num_turns": 0,
                "tool_names": list(handle.tool_names),
                "superseded": False,
                "cancelled": True,
            }
        if st == "failed":
            return {
                "conversation_id": self.conversation_id,
                "status": "ERROR",
                "response": final_text,
                "error": turn.error_message or "Codex turn failed",
                "duration_seconds": duration,
                "num_turns": 0,
                "tool_names": list(handle.tool_names),
                "superseded": False,
                "cancelled": False,
            }
        return {
            "conversation_id": self.conversation_id,
            "status": "SUCCESS",
            "response": final_text,
            "error": "",
            "duration_seconds": duration,
            "num_turns": 1,
            "tool_names": list(handle.tool_names),
            "superseded": False,
            "cancelled": False,
        }

    async def run_turn(
        self,
        prompt: str,
        *,
        cwd: str,
        model: str = "",
        effort: str = "",
        approval_policy: str = "never",
        sandbox_mode: str = "workspace-write",
        allow_steer: bool = True,
        timeout: float = 600.0,
        max_wall_timeout: float = 0.0,
        on_step: StepCallback | None = None,
        on_text: TextCallback | None = None,
    ) -> dict[str, Any]:
        started = time.monotonic()
        self.cancel_idle_timer()

        if allow_steer and self.active_turn is not None:
            turn = self.active_turn
            if not turn.turn_id:
                try:
                    await asyncio.wait_for(turn.started_event.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass
            if self.active_turn is turn and turn.turn_id:
                steer_resp = await self.rpc(
                    "turn/steer",
                    {
                        "threadId": self.conversation_id,
                        "expectedTurnId": turn.turn_id,
                        "input": [{"type": "text", "text": prompt}],
                    },
                    timeout=15.0,
                )
                if "error" not in steer_resp and self.active_turn is turn:
                    prev = turn.current_handle
                    prev.superseded = True
                    prev.done_event.set()
                    new_handle = _CodexCallerHandle(on_step=on_step, on_text=on_text)
                    turn.current_handle = new_handle
                    turn.saw_tool_since_last_text = False
                    turn.touch()
                    logger.info("Steered active Codex turn %s on thread %s.", turn.turn_id, self.conversation_id[:12])
                    try:
                        await wait_with_activity(
                            new_handle.done_event.wait(),
                            get_last_activity=lambda: turn.last_activity_at,
                            activity_event=turn.activity_event,
                            idle_timeout=timeout,
                            max_wall_timeout=max_wall_timeout,
                            started=started,
                            label="Codex",
                        )
                    except asyncio.TimeoutError:
                        try:
                            await self.interrupt_turn()
                        except Exception as exc:
                            logger.debug("Codex interrupt after steer timeout failed: %s", exc)
                        raise
                    finally:
                        if self.active_turn is turn and turn.current_handle is new_handle:
                            self.active_turn = None
                            self.idle_event.set()
                    if not new_handle.superseded:
                        self.last_used_at = time.monotonic()
                    return await self._finalize_caller_handle(new_handle, turn, started)
                logger.debug("Codex turn/steer fell back to turn/start (%s).", steer_resp.get("error"))

        while self.active_turn is not None and self.alive:
            await self.idle_event.wait()

        handle = _CodexCallerHandle(on_step=on_step, on_text=on_text)
        turn = _CodexTurnState(current_handle=handle)
        self.active_turn = turn
        self.idle_event.clear()

        params: dict[str, Any] = {
            "threadId": self.conversation_id,
            "cwd": cwd,
            "approvalPolicy": approval_policy or "never",
            "sandboxPolicy": self._build_turn_sandbox_policy(sandbox_mode, cwd),
            "input": [{"type": "text", "text": prompt}],
        }
        if model:
            params["model"] = model
        if effort:
            params["effort"] = effort

        try:
            start_resp = await self.rpc("turn/start", params, timeout=45.0)
            if "error" in start_resp:
                err_obj = start_resp["error"]
                err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                turn.final_status = "failed"
                turn.error_message = str(err_msg or "Codex turn/start error")
                return await self._finalize_caller_handle(handle, turn, started)

            res = start_resp.get("result") if isinstance(start_resp.get("result"), dict) else {}
            t_obj = res.get("turn") if isinstance(res.get("turn"), dict) else {}
            tid = str(t_obj.get("id") or "").strip()
            if tid and not turn.turn_id:
                turn.turn_id = tid
                turn.started_event.set()
            turn.touch()

            await wait_with_activity(
                handle.done_event.wait(),
                get_last_activity=lambda: turn.last_activity_at,
                activity_event=turn.activity_event,
                idle_timeout=timeout,
                max_wall_timeout=max_wall_timeout,
                started=started,
                label="Codex",
            )
            if not handle.superseded:
                self.last_used_at = time.monotonic()
            return await self._finalize_caller_handle(handle, turn, started)
        except asyncio.TimeoutError:
            try:
                await self.interrupt_turn()
            except Exception as exc:
                logger.debug("Codex interrupt after timeout failed: %s", exc)
            raise
        finally:
            if self.active_turn is turn and turn.current_handle is handle:
                self.active_turn = None
                self.idle_event.set()
            elif self.active_turn is turn and handle.done_event.is_set() and turn.current_handle.done_event.is_set():
                self.active_turn = None
                self.idle_event.set()

    async def interrupt_turn(self) -> bool:
        turn = self.active_turn
        if turn is None or not self.alive or not self.conversation_id:
            return False
        if not turn.turn_id:
            try:
                await asyncio.wait_for(turn.started_event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
        if not turn.turn_id:
            return False
        resp = await self.rpc(
            "turn/interrupt",
            {"threadId": self.conversation_id, "turnId": turn.turn_id},
            timeout=10.0,
        )
        return "error" not in resp

    async def compact_thread(self, timeout: float = 60.0) -> None:
        if not self.conversation_id:
            raise RuntimeError("Codex thread is not initialized.")
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[None] = loop.create_future()
        self._compact_waiter = waiter
        try:
            resp = await self.rpc("thread/compact/start", {"threadId": self.conversation_id}, timeout=20.0)
            if "error" in resp:
                raise RuntimeError(f"Codex thread/compact/start failed: {resp['error']}")
            try:
                await asyncio.wait_for(waiter, timeout=timeout)
            except asyncio.TimeoutError:
                logger.debug("Timed out waiting for Codex thread/compacted notification; thread/compact/start accepted.")
        finally:
            if self._compact_waiter is waiter:
                self._compact_waiter = None

    def cancel_idle_timer(self) -> None:
        if self.idle_timer is not None and not self.idle_timer.done():
            self.idle_timer.cancel()
        self.idle_timer = None

    async def close_gracefully(self, wait_timeout: float = 5.0) -> None:
        self.cancel_idle_timer()
        if self.proc.stdin is not None and not self.proc.stdin.is_closing():
            try:
                self.proc.stdin.close()
            except Exception:
                pass
        if self.proc.returncode is None:
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=wait_timeout)
            except asyncio.TimeoutError:
                await self.terminate()
                return
        await self._cancel_tasks()

    async def terminate(self) -> None:
        self.cancel_idle_timer()
        if self.proc.returncode is None:
            try:
                self.proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                try:
                    self.proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await self.proc.wait()
                except Exception:
                    pass
        await self._cancel_tasks()

    async def _cancel_tasks(self) -> None:
        tasks = [self._reader_task, self._stderr_task, *list(self._bg_tasks)]
        for t in tasks:
            if not t.done():
                t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._bg_tasks.clear()
