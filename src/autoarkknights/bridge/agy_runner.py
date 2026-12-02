from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from autoarkknights.config import AgyBridgeConfig

logger = logging.getLogger(__name__)


def _normalize_proxy_endpoint(raw: str, default_scheme: str = "http") -> str:
    val = raw.strip()
    if not val:
        return ""
    if "://" in val:
        return val
    return f"{default_scheme}://{val}"


def parse_windows_proxy_server(proxy_server: str) -> tuple[str, str]:
    """Parse Windows Internet Settings ProxyServer value into (http_proxy, https_proxy)."""
    raw = (proxy_server or "").strip()
    if not raw:
        return "", ""

    if "=" not in raw:
        url = _normalize_proxy_endpoint(raw, "http")
        return url, url

    mapping: dict[str, str] = {}
    for item in raw.split(";"):
        if "=" not in item:
            continue
        proto, addr = item.split("=", 1)
        proto_low = proto.strip().lower()
        addr_clean = addr.strip()
        if proto_low and addr_clean:
            mapping[proto_low] = addr_clean

    http_url = _normalize_proxy_endpoint(mapping.get("http", ""), "http")
    https_url = _normalize_proxy_endpoint(mapping.get("https", ""), "http")
    socks_raw = mapping.get("socks", "")
    socks_url = _normalize_proxy_endpoint(socks_raw, "socks5") if socks_raw else ""

    if not http_url:
        http_url = https_url or socks_url
    if not https_url:
        https_url = http_url or socks_url
    return http_url, https_url


def detect_windows_system_proxy() -> tuple[str, str]:
    """Read Windows HKCU Internet Settings proxy if enabled. Returns (http_proxy, https_proxy)."""
    if os.name != "nt":
        return "", ""
    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if int(enabled) != 1:
                return "", ""
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            return parse_windows_proxy_server(str(server or ""))
    except Exception as exc:
        logger.debug("Could not read Windows system proxy: %s", exc)
        return "", ""


def build_agy_subprocess_env(proxy_url: str = "auto", base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build subprocess environment for `agy` with system proxy propagation and loopback NO_PROXY guard."""
    env = dict(os.environ if base_env is None else base_env)

    mode = (proxy_url or "").strip()
    mode_low = mode.lower()
    if mode_low in ("none", "direct", "off", "false"):
        pass
    elif mode_low in ("", "auto"):
        has_http = bool(env.get("HTTP_PROXY") or env.get("http_proxy"))
        has_https = bool(env.get("HTTPS_PROXY") or env.get("https_proxy"))
        if not (has_http and has_https):
            sys_http, sys_https = detect_windows_system_proxy()
            if sys_http and not has_http:
                env["HTTP_PROXY"] = sys_http
                env["http_proxy"] = sys_http
            if sys_https and not has_https:
                env["HTTPS_PROXY"] = sys_https
                env["https_proxy"] = sys_https
    else:
        explicit = _normalize_proxy_endpoint(mode, "http")
        if explicit:
            env["HTTP_PROXY"] = explicit
            env["http_proxy"] = explicit
            env["HTTPS_PROXY"] = explicit
            env["https_proxy"] = explicit

    # Always bypass proxy for local loopback so http://127.0.0.1:8765/mcp never gets 502 from Clash/V2Ray
    existing_no_proxy = env.get("NO_PROXY") or env.get("no_proxy") or ""
    parts = [p.strip() for p in existing_no_proxy.split(",") if p.strip()]
    for loopback in ("127.0.0.1", "localhost", "::1"):
        if loopback not in parts:
            parts.append(loopback)
    merged_no_proxy = ",".join(parts)
    env["NO_PROXY"] = merged_no_proxy
    env["no_proxy"] = merged_no_proxy
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def resolve_agy_binary(configured: str = "agy") -> str:
    """Resolve the `agy` CLI executable path across PATH and Windows default install directory."""
    raw = (configured or "agy").strip()
    if raw and Path(raw).is_file():
        return str(Path(raw).resolve())

    found = shutil.which(raw)
    if found:
        return found

    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        if local_app_data:
            for name in ("agy.exe", "agy.cmd", "agy.bat"):
                cand = Path(local_app_data) / "agy" / "bin" / name
                if cand.is_file():
                    return str(cand)
        user_profile = os.environ.get("USERPROFILE", "")
        if user_profile:
            for name in ("agy.exe", "agy.cmd"):
                cand = Path(user_profile) / ".local" / "bin" / name
                if cand.is_file():
                    return str(cand)
    else:
        cand = Path.home() / ".local" / "bin" / "agy"
        if cand.is_file():
            return str(cand)

    return raw


@dataclass
class AgyTurnResult:
    conversation_id: str
    status: str
    response: str
    error: str = ""
    duration_seconds: float = 0.0
    num_turns: int = 0
    tool_names: list[str] = field(default_factory=list)
    superseded: bool = False
    cancelled: bool = False

    @property
    def ok(self) -> bool:
        return self.status.upper() == "SUCCESS" and not self.error


StepCallback = Callable[[dict[str, Any]], Awaitable[None]]
TextCallback = Callable[[str, str], Awaitable[None]]


@dataclass
class _AcpTurnState:
    rpc_id: int
    text_parts: list[str] = field(default_factory=list)
    tool_names: list[str] = field(default_factory=list)
    on_step: StepCallback | None = None
    on_text: TextCallback | None = None
    saw_tool_since_last_text: bool = False
    superseded: bool = False


class _LiveAcpProcess:
    """Wraps a persistent `agy acp` JSON-RPC subprocess supporting native mid-turn steering and hot model switch."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc
        self.conversation_id: str = ""
        self.persona_key: str = ""
        self.available_models: list[tuple[str, str]] = []
        self.stderr_tail: list[str] = []
        self.idle_timer: asyncio.Task[None] | None = None
        self.last_used_at: float = time.monotonic()

        self.idle_event: asyncio.Event = asyncio.Event()
        self.idle_event.set()
        self.active_turn: _AcpTurnState | None = None

        self._next_rpc_id: int = 1
        self._pending_rpc: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._write_lock: asyncio.Lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._stderr_task: asyncio.Task[None] = asyncio.create_task(self._drain_stderr(), name="agy:acp_stderr")
        self._reader_task: asyncio.Task[None] = asyncio.create_task(self._read_stdout(), name="agy:acp_stdout")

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
                    logger.debug("[agy acp stderr] %s", line)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def send_raw(self, payload: dict[str, Any]) -> None:
        if self.proc.stdin is None or self.proc.stdin.is_closing():
            raise RuntimeError("agy acp stdin pipe is unavailable.")
        raw = (json.dumps(payload, ensure_ascii=True) + "\n").encode("utf-8")
        async with self._write_lock:
            self.proc.stdin.write(raw)
            await self.proc.stdin.drain()

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self.send_raw({"jsonrpc": "2.0", "method": method, "params": params})

    async def rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        rpc_id: int | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        rid = rpc_id if rpc_id is not None else self.alloc_rpc_id()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_rpc[rid] = fut
        try:
            await self.send_raw({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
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
        params = obj.get("params") or {}
        if method == "session/request_permission":
            options = params.get("options") or []
            chosen_id = "allow"
            if isinstance(options, list) and options:
                # Prefer allow_once / allow_always over reject options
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
                    logger.debug("[agy acp non-json stdout] %s", line[:200])
                    continue
                if not isinstance(obj, dict):
                    continue

                if "id" in obj and "method" not in obj:
                    rid = obj.get("id")
                    fut = self._pending_rpc.get(rid)
                    if fut is not None and not fut.done():
                        fut.set_result(obj)
                elif "id" in obj and "method" in obj:
                    self._spawn_bg(self._handle_server_request(obj), name="agy:acp_srv_req")
                elif obj.get("method") == "session/update":
                    params = obj.get("params") or {}
                    upd = params.get("update") if isinstance(params, dict) else None
                    turn = self.active_turn
                    if isinstance(upd, dict) and turn is not None:
                        ut = str(upd.get("sessionUpdate") or "")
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

                                    self._spawn_bg(_run_text_cb(turn.on_text, txt, full_so_far), name="agy:acp_text_cb")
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

                                self._spawn_bg(_run_cb(turn.on_step, step_payload), name="agy:acp_step_cb")
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("ACP stdout reader exited with error: %s", exc)
        finally:
            stderr_hint = " | ".join(self.stderr_tail[-5:])
            err = RuntimeError(f"agy acp exited unexpectedly (code={self.proc.returncode}): {stderr_hint}")
            for fut in list(self._pending_rpc.values()):
                if not fut.done():
                    fut.set_exception(err)
            self._pending_rpc.clear()
            self.active_turn = None
            self.idle_event.set()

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


class _LiveAgyProcess:
    """Wraps a single warm `agy --input-format stream-json --output-format stream-json` subprocess."""

    def __init__(self, proc: asyncio.subprocess.Process, conversation_id: str = "") -> None:
        self.proc = proc
        self.conversation_id = conversation_id
        self.stderr_tail: list[str] = []
        self._stderr_task: asyncio.Task[None] = asyncio.create_task(self._drain_stderr(), name="agy:stderr")
        self.idle_timer: asyncio.Task[None] | None = None
        self.last_used_at: float = time.monotonic()

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None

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
                    logger.debug("[agy stderr] %s", line)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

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
        if self.alive:
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=wait_timeout)
            except asyncio.TimeoutError:
                await self.terminate()
        if not self._stderr_task.done():
            self._stderr_task.cancel()
            try:
                await self._stderr_task
            except (asyncio.CancelledError, Exception):
                pass

    async def terminate(self) -> None:
        self.cancel_idle_timer()
        if self.alive:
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
        if not self._stderr_task.done():
            self._stderr_task.cancel()
            try:
                await self._stderr_task
            except (asyncio.CancelledError, Exception):
                pass


def parse_agy_models_output(text: str) -> list[tuple[str, str]]:
    """Parse `agy models` stdout lines (`<slug>\\t<display_name>`) into ordered (slug, display_name) pairs."""
    models: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("fetching ") or line.lower().startswith("available "):
            continue
        if "\t" in line:
            slug, display = line.split("\t", 1)
        else:
            parts = line.split(None, 1)
            if not parts:
                continue
            slug = parts[0]
            display = parts[1] if len(parts) > 1 else slug
        slug = slug.strip()
        display = display.strip() or slug
        # Filter out obvious noise/error lines
        if not slug or " " in slug or slug.startswith("[") or ":" in slug:
            continue
        if slug not in seen:
            seen.add(slug)
            models.append((slug, display))
    return models


class AgyRunner:
    """On-demand Antigravity CLI (`agy`) runner with warm streaming reuse, idle auto-sleep, and conversation persistence."""

    def __init__(
        self,
        config: AgyBridgeConfig,
        command_override: list[str] | None = None,
    ) -> None:
        self.config = config
        self._command_override = list(command_override) if command_override else None

        self._sessions_path = Path(config.sessions_file)
        self._conversations: dict[str, str] = {}
        self._models: dict[str, str] = {}
        self._efforts: dict[str, str] = {}
        self._cached_models: list[tuple[str, str]] = []
        self._cached_models_ts: float = 0.0
        self._processes: dict[str, _LiveAgyProcess | _LiveAcpProcess] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._busy_keys: set[str] = set()

        self._load_sessions()

    def _track_child_pid(self, pid: int | None) -> None:
        if not pid or self._command_override is not None:
            return
        try:
            from autoarkknights.bridge.lifecycle import record_managed_pid

            record_managed_pid(self._sessions_path.parent, pid, kind="agy")
        except Exception:
            pass

    def _untrack_child_pid(self, pid: int | None) -> None:
        if not pid or self._command_override is not None:
            return
        try:
            from autoarkknights.bridge.lifecycle import remove_managed_pid

            remove_managed_pid(self._sessions_path.parent, pid)
        except Exception:
            pass

    @property
    def use_acp(self) -> bool:
        return (self.config.protocol or "acp").strip().lower() == "acp"

    @property
    def supports_steering(self) -> bool:
        return self.use_acp

    def _load_sessions(self) -> None:
        if not self._sessions_path.is_file():
            return
        try:
            data = json.loads(self._sessions_path.read_text(encoding="utf-8-sig"))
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
        except Exception as exc:
            logger.warning("Failed to load AGY sessions file %s: %s", self._sessions_path, exc)

    def _save_sessions(self) -> None:
        try:
            self._sessions_path.parent.mkdir(parents=True, exist_ok=True)
            self._sessions_path.write_text(
                json.dumps(
                    {
                        "conversations": self._conversations,
                        "models": self._models,
                        "efforts": self._efforts,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Failed to save AGY sessions file %s: %s", self._sessions_path, exc)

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
        return isinstance(live, _LiveAcpProcess) and live.active_turn is not None

    @staticmethod
    def _extract_persona_name(text: str, fallback: str) -> str:
        m_title = re.search(r"^\s*#\s*(?:全局)?角色设定[：:]\s*(.+?)\s*$", text, flags=re.MULTILINE)
        if m_title:
            return m_title.group(1).strip()
        m_id = re.search(r"【身份】[^\n]*?「([^」]+)」", text)
        if m_id:
            return m_id.group(1).strip()
        return fallback

    def resolve_persona(
        self,
        session_key: str | None = None,
        model_slug: str | None = None,
    ) -> tuple[str, str, str]:
        """Resolve active (persona_key, display_name, system_prompt_text) for session_key's active model."""
        personas = self.config.personas or {}
        if not personas:
            return "", "", ""

        slug = (model_slug if model_slug is not None else self.effective_model(session_key)).strip().lower()
        matched_key = ""
        if slug:
            if slug in personas:
                matched_key = slug
            else:
                # Longest prefix or substring match across configured persona family keys
                candidates = [k for k in personas.keys() if k != "default" and (slug.startswith(k) or k in slug)]
                if candidates:
                    matched_key = max(candidates, key=len)
                elif "default" in personas:
                    matched_key = "default"
        else:
            if "default" in personas:
                matched_key = "default"
            elif "gemini" in personas:
                matched_key = "gemini"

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

    def _conv_storage_key(self, session_key: str, persona_key: str = "") -> str:
        # Preserve backward-compatible key for default / gemini conversations; isolate other personas cleanly
        if not persona_key or persona_key in ("default", "gemini"):
            return session_key
        return f"{session_key}::persona:{persona_key}"

    def get_conversation_id(self, session_key: str) -> str | None:
        pkey, _, _ = self.resolve_persona(session_key)
        return self._conversations.get(self._conv_storage_key(session_key, pkey))

    def known_session_keys(self) -> list[str]:
        keys: list[str] = []
        for raw_k in list(self._conversations.keys()) + list(self._models.keys()):
            base_k = raw_k.split("::persona:", 1)[0]
            if base_k and base_k not in keys:
                keys.append(base_k)
        return keys

    def get_model_override(self, session_key: str) -> str:
        return self._models.get(session_key, "")

    def get_effort_override(self, session_key: str) -> str:
        return self._efforts.get(session_key, "")

    def effective_model(self, session_key: str | None = None) -> str:
        if session_key and self._models.get(session_key):
            return self._models[session_key]
        return self.config.model.strip()

    def effective_effort(self, session_key: str | None = None) -> str:
        if session_key and self._efforts.get(session_key):
            return self._efforts[session_key]
        return self.config.effort.strip()

    def is_process_warm(self, session_key: str) -> bool:
        live = self._processes.get(session_key)
        return bool(live and live.alive)

    def _base_cli_cmd(self) -> list[str]:
        if self._command_override is not None:
            return list(self._command_override)
        return [resolve_agy_binary(self.config.agy_bin)]

    def _build_command(
        self,
        session_key: str | None = None,
        resume_conversation_id: str | None = None,
    ) -> list[str]:
        cmd = self._base_cli_cmd()
        cmd.extend(["--input-format", "stream-json", "--output-format", "stream-json"])
        if resume_conversation_id:
            cmd.extend(["--conversation", resume_conversation_id])
        model = self.effective_model(session_key)
        if model:
            cmd.extend(["--model", model])
        effort = self.effective_effort(session_key)
        if effort:
            cmd.extend(["--effort", effort])
        if self.config.dangerously_skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        elif self.config.mode.strip():
            cmd.extend(["--mode", self.config.mode.strip()])
        return cmd

    def _build_acp_command(self) -> list[str]:
        cmd = self._base_cli_cmd()
        cmd.append("acp")
        if self.config.dangerously_skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        return cmd

    async def run_cli_oneshot(self, args: list[str], timeout: float = 30.0) -> tuple[int, str, str]:
        """Run a standalone non-streaming `agy` CLI command (e.g. `models`, `-p /model`, `-p /usage`)."""
        cmd = self._base_cli_cmd() + list(args)
        cwd = str(Path(self.config.workdir).resolve()) if self.config.workdir else None
        env = build_agy_subprocess_env(proxy_url=self.config.proxy_url)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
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

    async def list_models(self, force_refresh: bool = False) -> list[tuple[str, str]]:
        now = time.monotonic()
        if not force_refresh and self._cached_models and (now - self._cached_models_ts) < 300.0:
            return list(self._cached_models)
        rc, out, err = await self.run_cli_oneshot(["models"], timeout=30.0)
        models = parse_agy_models_output(out)
        if not models and rc != 0:
            raise RuntimeError(err or out or f"agy models exited with code {rc}")
        if models:
            self._cached_models = models
            self._cached_models_ts = now
        return list(models)

    async def get_default_model(self) -> tuple[str, str]:
        rc, out, _ = await self.run_cli_oneshot(["-p", "/model"], timeout=25.0)
        if rc == 0 and out:
            parsed = parse_agy_models_output(out)
            if parsed:
                return parsed[0]
        return "", ""

    async def _spawn_and_init_acp(self, session_key: str) -> _LiveAcpProcess:
        cmd = self._build_acp_command()
        cwd = str(Path(self.config.workdir).resolve()) if self.config.workdir else str(Path.cwd().resolve())
        env = build_agy_subprocess_env(proxy_url=self.config.proxy_url)

        logger.info(
            "Spawning agy ACP subprocess: %s (cwd=%s, HTTPS_PROXY=%s)",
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
        )
        self._track_child_pid(proc.pid)
        live = _LiveAcpProcess(proc=proc)
        try:
            init_resp = await live.rpc(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "autoarkknights", "version": "1.0"},
                },
                timeout=30.0,
            )
            if "error" in init_resp:
                raise RuntimeError(f"ACP initialize failed: {init_resp['error']}")

            persona_key, persona_disp, persona_prompt = self.resolve_persona(session_key)
            conv_key = self._conv_storage_key(session_key, persona_key)
            meta_arg = {"antigravity": {"systemPrompt": {"append": persona_prompt}}} if persona_prompt else None

            saved_cid = self._conversations.get(conv_key)
            sess_resp: dict[str, Any] | None = None
            if saved_cid:
                resume_params: dict[str, Any] = {"sessionId": saved_cid, "cwd": cwd, "mcpServers": []}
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
                new_params: dict[str, Any] = {"cwd": cwd, "mcpServers": []}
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
                logger.info("Initialized ACP session %s with persona=%s (%s).", sid[:12], persona_disp, persona_key)
            if self._conversations.get(conv_key) != sid:
                self._conversations[conv_key] = sid
                self._save_sessions()

            # Harvest available models list directly from ACP session metadata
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
                    self._cached_models = parsed_models
                    self._cached_models_ts = time.monotonic()

            # Apply configured mode, model, and effort on the newly ready session
            mode_val = (self.config.mode or "").strip()
            if mode_val and not self.config.dangerously_skip_permissions:
                try:
                    await live.rpc("session/set_mode", {"sessionId": sid, "modeId": mode_val}, timeout=10.0)
                except Exception as exc:
                    logger.debug("ACP session/set_mode(%s) failed: %s", mode_val, exc)

            model_val = self.effective_model(session_key)
            if model_val:
                try:
                    await live.rpc("session/set_model", {"sessionId": sid, "modelId": model_val}, timeout=10.0)
                except Exception as exc:
                    logger.warning("ACP session/set_model(%s) failed: %s", model_val, exc)

            effort_val = self.effective_effort(session_key)
            if effort_val:
                try:
                    await live.rpc(
                        "session/set_config_option",
                        {"sessionId": sid, "configId": "thought_level", "value": effort_val},
                        timeout=10.0,
                    )
                except Exception as exc:
                    logger.warning("ACP set thought_level(%s) failed: %s", effort_val, exc)

            return live
        except Exception:
            await live.terminate()
            raise

    async def _ensure_acp_session(self, session_key: str) -> _LiveAcpProcess:
        expected_persona, _, _ = self.resolve_persona(session_key)
        existing = self._processes.get(session_key)
        if (
            isinstance(existing, _LiveAcpProcess)
            and existing.alive
            and existing.conversation_id
            and existing.persona_key == expected_persona
        ):
            return existing

        lock = self._lock_for(session_key)
        async with lock:
            existing = self._processes.get(session_key)
            if (
                isinstance(existing, _LiveAcpProcess)
                and existing.alive
                and existing.conversation_id
                and existing.persona_key == expected_persona
            ):
                return existing
            if existing is not None:
                self._processes.pop(session_key, None)
                await existing.terminate()
            live = await self._spawn_and_init_acp(session_key)
            self._processes[session_key] = live
            return live

    async def prewarm(self, session_key: str) -> bool:
        """Eagerly spawn a warm `agy` subprocess for session_key so the first user message avoids cold-start."""
        if self.use_acp:
            expected_persona, _, _ = self.resolve_persona(session_key)
            existing = self._processes.get(session_key)
            if (
                isinstance(existing, _LiveAcpProcess)
                and existing.alive
                and existing.conversation_id
                and existing.persona_key == expected_persona
            ):
                return False
            await self._ensure_acp_session(session_key)
            logger.info("Pre-warmed agy ACP session for session=%s.", session_key)
            return True

        lock = self._lock_for(session_key)
        async with lock:
            existing = self._processes.get(session_key)
            if existing is not None and existing.alive:
                return False
            saved_cid = self._conversations.get(session_key)
            live = await self._spawn_process(session_key=session_key, resume_conversation_id=saved_cid)
            self._processes[session_key] = live
            logger.info("Pre-warmed agy subprocess for session=%s (resume=%s).", session_key, bool(saved_cid))
            return True

    async def set_model(self, session_key: str, model_slug: str) -> bool:
        """Update model override for session_key.

        Hot-switches in-place in ACP mode when the resolved persona stays the same;
        cycles to the target persona's isolated ACP session when switching across personas (e.g. Gemini <-> Claude).
        Returns True if the active persona changed.
        """
        old_persona, _, _ = self.resolve_persona(session_key)
        slug = model_slug.strip()
        if slug:
            self._models[session_key] = slug
        else:
            self._models.pop(session_key, None)
        self._save_sessions()
        new_persona, _, _ = self.resolve_persona(session_key)
        persona_changed = old_persona != new_persona

        if self.use_acp and not persona_changed:
            live = self._processes.get(session_key)
            if isinstance(live, _LiveAcpProcess) and live.alive and live.conversation_id and slug:
                try:
                    resp = await live.rpc(
                        "session/set_model",
                        {"sessionId": live.conversation_id, "modelId": slug},
                        timeout=10.0,
                    )
                    if "error" not in resp:
                        logger.info("Hot-switched ACP model for %s -> %s", session_key, slug)
                        return False
                except Exception as exc:
                    logger.warning("ACP hot set_model failed (%s); recycling process.", exc)

        lock = self._lock_for(session_key)
        async with lock:
            live = self._processes.pop(session_key, None)
            if live is not None:
                await live.close_gracefully(wait_timeout=3.0)
        if self.config.prewarm_on_startup and int(self.config.idle_timeout_seconds) < 0:
            asyncio.create_task(self._safe_prewarm(session_key), name=f"agy:prewarm:{session_key[:8]}")
        return persona_changed

    async def set_effort(self, session_key: str, effort: str) -> None:
        """Update reasoning effort override for session_key (hot-switched in ACP mode when warm)."""
        val = effort.strip().lower()
        if val:
            self._efforts[session_key] = val
        else:
            self._efforts.pop(session_key, None)
        self._save_sessions()

        if self.use_acp:
            live = self._processes.get(session_key)
            if isinstance(live, _LiveAcpProcess) and live.alive and live.conversation_id and val:
                try:
                    resp = await live.rpc(
                        "session/set_config_option",
                        {"sessionId": live.conversation_id, "configId": "thought_level", "value": val},
                        timeout=10.0,
                    )
                    if "error" not in resp:
                        logger.info("Hot-switched ACP thought_level for %s -> %s", session_key, val)
                        return
                except Exception as exc:
                    logger.warning("ACP hot set_effort failed (%s); recycling process.", exc)

        lock = self._lock_for(session_key)
        async with lock:
            live = self._processes.pop(session_key, None)
            if live is not None:
                await live.close_gracefully(wait_timeout=3.0)
        if self.config.prewarm_on_startup and int(self.config.idle_timeout_seconds) < 0:
            asyncio.create_task(self._safe_prewarm(session_key), name=f"agy:prewarm:{session_key[:8]}")

    async def _safe_prewarm(self, session_key: str) -> None:
        try:
            await self.prewarm(session_key)
        except Exception as exc:
            logger.warning("Background agy prewarm failed for %s: %s", session_key, exc)

    async def _spawn_process(
        self,
        session_key: str | None = None,
        resume_conversation_id: str | None = None,
    ) -> _LiveAgyProcess:
        cmd = self._build_command(session_key=session_key, resume_conversation_id=resume_conversation_id)
        cwd = str(Path(self.config.workdir).resolve()) if self.config.workdir else None
        env = build_agy_subprocess_env(proxy_url=self.config.proxy_url)

        logger.info(
            "Spawning agy subprocess: %s (cwd=%s, HTTPS_PROXY=%s)",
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
            limit=8 * 1024 * 1024,  # 8 MB line buffer for rich tool_info / OCR JSON lines
        )
        self._track_child_pid(proc.pid)
        return _LiveAgyProcess(proc=proc, conversation_id=resume_conversation_id or "")

    def _schedule_idle_close(self, session_key: str, live: _LiveAgyProcess | _LiveAcpProcess) -> None:
        live.cancel_idle_timer()
        timeout = int(self.config.idle_timeout_seconds)
        if timeout < 0:
            # Always keep warm: never close on idle
            return
        if timeout == 0:
            # Pure one-shot mode: close immediately after turn completes
            async def _immediate_close() -> None:
                if not self.is_busy(session_key) and self._processes.get(session_key) is live:
                    self._processes.pop(session_key, None)
                    await live.close_gracefully()

            live.idle_timer = asyncio.create_task(_immediate_close(), name=f"agy:close:{session_key[:8]}")
            return

        async def _idle_sleep() -> None:
            try:
                await asyncio.sleep(timeout)
                if not self.is_busy(session_key) and self._processes.get(session_key) is live:
                    logger.info("Closing idle agy subprocess for session=%s after %ds.", session_key, timeout)
                    self._processes.pop(session_key, None)
                    await live.close_gracefully()
            except asyncio.CancelledError:
                pass

        live.idle_timer = asyncio.create_task(_idle_sleep(), name=f"agy:idle:{session_key[:8]}")

    async def _execute_turn_on_process(
        self,
        live: _LiveAgyProcess,
        prompt: str,
        on_step: StepCallback | None = None,
        on_text: TextCallback | None = None,
    ) -> AgyTurnResult:
        if live.proc.stdin is None or live.proc.stdout is None:
            raise RuntimeError("agy subprocess stdio pipes are unavailable.")

        live.cancel_idle_timer()
        # Use ensure_ascii=True so JSON sent over Windows stdin pipes is 100% immune to GBK/codepage issues
        msg_line = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=True) + "\n"
        live.proc.stdin.write(msg_line.encode("utf-8"))
        await live.proc.stdin.drain()

        tool_names: list[str] = []
        delta_parts: list[str] = []
        started = time.monotonic()
        timeout = max(15.0, float(self.config.turn_timeout_seconds))

        while True:
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise asyncio.TimeoutError(f"agy turn timed out after {timeout:.0f}s")

            raw_line = await asyncio.wait_for(live.proc.stdout.readline(), timeout=remaining)
            if not raw_line:
                rc = await live.proc.wait()
                stderr_hint = " | ".join(live.stderr_tail[-5:])
                raise RuntimeError(f"agy exited unexpectedly (code={rc}) before result: {stderr_hint}")

            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                logger.debug("[agy non-json stdout] %s", line[:200])
                continue

            ev_type = ev.get("event")
            if ev_type == "init":
                cid = str(ev.get("conversation_id") or "").strip()
                if cid:
                    live.conversation_id = cid
            elif ev_type == "step_update":
                su = ev.get("step_update") or {}
                if isinstance(su, dict):
                    cid = str(su.get("conversation_id") or "").strip()
                    if cid:
                        live.conversation_id = cid
                    delta = su.get("text_delta")
                    if isinstance(delta, str) and delta:
                        delta_parts.append(delta)
                        if on_text is not None:
                            try:
                                await on_text(delta, "".join(delta_parts))
                            except Exception as exc:
                                logger.debug("on_text callback error: %s", exc)
                    tname = su.get("tool_name")
                    if isinstance(tname, str) and tname and tname not in tool_names:
                        tool_names.append(tname)
                    if on_step is not None:
                        try:
                            await on_step(su)
                        except Exception as exc:
                            logger.debug("on_step callback error: %s", exc)
            elif ev_type == "result":
                res = ev.get("result") or {}
                cid = str(res.get("conversation_id") or live.conversation_id or "").strip()
                if cid:
                    live.conversation_id = cid
                live.last_used_at = time.monotonic()
                final_resp = str(res.get("response") or "").strip()
                if not final_resp and delta_parts:
                    final_resp = "".join(delta_parts).strip()
                return AgyTurnResult(
                    conversation_id=cid,
                    status=str(res.get("status") or "UNKNOWN"),
                    response=final_resp,
                    error=str(res.get("error") or "").strip(),
                    duration_seconds=float(res.get("duration_seconds") or (time.monotonic() - started)),
                    num_turns=int(res.get("num_turns") or 0),
                    tool_names=tool_names,
                )

    async def _ask_acp(
        self,
        session_key: str,
        prompt: str,
        *,
        allow_steer: bool = True,
        on_step: StepCallback | None = None,
        on_text: TextCallback | None = None,
    ) -> AgyTurnResult:
        live = await self._ensure_acp_session(session_key)
        if not allow_steer:
            while live.active_turn is not None and live.alive:
                await live.idle_event.wait()
            live = await self._ensure_acp_session(session_key)

        live.cancel_idle_timer()
        rid = live.alloc_rpc_id()
        turn = _AcpTurnState(rpc_id=rid, on_step=on_step, on_text=on_text)

        prev = live.active_turn
        if prev is not None:
            prev.superseded = True
            logger.info(
                "Steering active ACP turn (prev rpc_id=%d -> new rpc_id=%d) for session=%s.",
                prev.rpc_id,
                rid,
                session_key,
            )

        live.active_turn = turn
        live.idle_event.clear()
        self._busy_keys.add(session_key)
        started = time.monotonic()
        timeout = max(15.0, float(self.config.turn_timeout_seconds))

        try:
            resp = await live.rpc(
                "session/prompt",
                {
                    "sessionId": live.conversation_id,
                    "prompt": [{"type": "text", "text": prompt}],
                },
                rpc_id=rid,
                timeout=timeout,
            )
        except Exception:
            if live.active_turn is turn:
                live.active_turn = None
                live.idle_event.set()
                self._busy_keys.discard(session_key)
            if not live.alive:
                if self._processes.get(session_key) is live:
                    self._processes.pop(session_key, None)
                await live.terminate()
            raise

        duration = time.monotonic() - started
        is_current = live.active_turn is turn
        if is_current:
            live.active_turn = None
            live.idle_event.set()
            self._busy_keys.discard(session_key)
            live.last_used_at = time.monotonic()

        if turn.superseded:
            return AgyTurnResult(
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
            return AgyTurnResult(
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
            return AgyTurnResult(
                conversation_id=live.conversation_id,
                status="CANCELLED",
                response=final_text,
                duration_seconds=duration,
                tool_names=list(turn.tool_names),
                cancelled=True,
            )

        if is_current:
            self._schedule_idle_close(session_key, live)

        return AgyTurnResult(
            conversation_id=live.conversation_id,
            status="SUCCESS",
            response=final_text,
            duration_seconds=duration,
            num_turns=1,
            tool_names=list(turn.tool_names),
        )

    async def ask(
        self,
        session_key: str,
        prompt: str,
        *,
        allow_steer: bool = True,
        on_step: StepCallback | None = None,
        on_text: TextCallback | None = None,
    ) -> AgyTurnResult:
        if self.use_acp:
            return await self._ask_acp(
                session_key,
                prompt,
                allow_steer=allow_steer,
                on_step=on_step,
                on_text=on_text,
            )

        lock = self._lock_for(session_key)
        async with lock:
            self._busy_keys.add(session_key)
            try:
                live = self._processes.get(session_key)
                resumed_freshly = False

                if not isinstance(live, _LiveAgyProcess) or not live.alive:
                    saved_cid = self._conversations.get(session_key)
                    resumed_freshly = bool(saved_cid)
                    live = await self._spawn_process(session_key=session_key, resume_conversation_id=saved_cid)
                    self._processes[session_key] = live

                try:
                    result = await self._execute_turn_on_process(live, prompt, on_step=on_step, on_text=on_text)
                except Exception as exc:
                    # Drop dead/broken process
                    self._processes.pop(session_key, None)
                    await live.terminate()

                    # If a saved --conversation ID failed on fresh spawn, auto-recover once with a new session
                    if resumed_freshly:
                        logger.warning(
                            "Resuming agy conversation failed for %s (%s); retrying with a fresh conversation.",
                            session_key,
                            exc,
                        )
                        self._conversations.pop(session_key, None)
                        self._save_sessions()
                        live = await self._spawn_process(session_key=session_key, resume_conversation_id=None)
                        self._processes[session_key] = live
                        result = await self._execute_turn_on_process(live, prompt, on_step=on_step, on_text=on_text)
                    else:
                        raise

                if result.conversation_id:
                    if self._conversations.get(session_key) != result.conversation_id:
                        self._conversations[session_key] = result.conversation_id
                        self._save_sessions()

                # If agy returned terminal ERROR, close process so next turn starts clean
                if not result.ok:
                    self._processes.pop(session_key, None)
                    await live.close_gracefully()
                else:
                    self._schedule_idle_close(session_key, live)

                return result
            finally:
                self._busy_keys.discard(session_key)

    async def abort(self, session_key: str, *, force_kill: bool = False) -> bool:
        live = self._processes.get(session_key)
        if live is None:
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
        await live.terminate()
        return True

    async def reset(self, session_key: str) -> None:
        await self.abort(session_key, force_kill=True)
        pkey, _, _ = self.resolve_persona(session_key)
        conv_key = self._conv_storage_key(session_key, pkey)
        if conv_key in self._conversations:
            self._conversations.pop(conv_key, None)
            self._save_sessions()
        if self.config.prewarm_on_startup and int(self.config.idle_timeout_seconds) < 0:
            asyncio.create_task(self._safe_prewarm(session_key), name=f"agy:prewarm:{session_key[:8]}")

    async def shutdown(self) -> None:
        items = list(self._processes.items())
        self._processes.clear()
        for _, live in items:
            pid = live.proc.pid
            await live.close_gracefully(wait_timeout=3.0)
            self._untrack_child_pid(pid)
