from __future__ import annotations

import asyncio
import json
import logging
import os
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

    @property
    def ok(self) -> bool:
        return self.status.upper() == "SUCCESS" and not self.error


StepCallback = Callable[[dict[str, Any]], Awaitable[None]]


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
        self._processes: dict[str, _LiveAgyProcess] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._busy_keys: set[str] = set()

        self._load_sessions()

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
        return session_key in self._busy_keys

    def get_conversation_id(self, session_key: str) -> str | None:
        return self._conversations.get(session_key)

    def known_session_keys(self) -> list[str]:
        keys: list[str] = []
        for k in list(self._conversations.keys()) + list(self._models.keys()):
            if k and k not in keys:
                keys.append(k)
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

    async def prewarm(self, session_key: str) -> bool:
        """Eagerly spawn a warm `agy` subprocess for session_key so the first user message avoids cold-start."""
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

    async def set_model(self, session_key: str, model_slug: str) -> None:
        """Update model override for session_key and recycle warm subprocess while preserving conversation_id."""
        lock = self._lock_for(session_key)
        async with lock:
            slug = model_slug.strip()
            if slug:
                self._models[session_key] = slug
            else:
                self._models.pop(session_key, None)
            self._save_sessions()
            live = self._processes.pop(session_key, None)
            if live is not None:
                await live.close_gracefully(wait_timeout=3.0)
        if self.config.prewarm_on_startup and int(self.config.idle_timeout_seconds) < 0:
            asyncio.create_task(self._safe_prewarm(session_key), name=f"agy:prewarm:{session_key[:8]}")

    async def set_effort(self, session_key: str, effort: str) -> None:
        """Update reasoning effort override for session_key and recycle warm subprocess while preserving conversation_id."""
        lock = self._lock_for(session_key)
        async with lock:
            val = effort.strip().lower()
            if val:
                self._efforts[session_key] = val
            else:
                self._efforts.pop(session_key, None)
            self._save_sessions()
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
        return _LiveAgyProcess(proc=proc, conversation_id=resume_conversation_id or "")

    def _schedule_idle_close(self, session_key: str, live: _LiveAgyProcess) -> None:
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
    ) -> AgyTurnResult:
        if live.proc.stdin is None or live.proc.stdout is None:
            raise RuntimeError("agy subprocess stdio pipes are unavailable.")

        live.cancel_idle_timer()
        # Use ensure_ascii=True so JSON sent over Windows stdin pipes is 100% immune to GBK/codepage issues
        msg_line = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=True) + "\n"
        live.proc.stdin.write(msg_line.encode("utf-8"))
        await live.proc.stdin.drain()

        tool_names: list[str] = []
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
                return AgyTurnResult(
                    conversation_id=cid,
                    status=str(res.get("status") or "UNKNOWN"),
                    response=str(res.get("response") or "").strip(),
                    error=str(res.get("error") or "").strip(),
                    duration_seconds=float(res.get("duration_seconds") or (time.monotonic() - started)),
                    num_turns=int(res.get("num_turns") or 0),
                    tool_names=tool_names,
                )

    async def ask(
        self,
        session_key: str,
        prompt: str,
        on_step: StepCallback | None = None,
    ) -> AgyTurnResult:
        lock = self._lock_for(session_key)
        async with lock:
            self._busy_keys.add(session_key)
            try:
                live = self._processes.get(session_key)
                resumed_freshly = False

                if live is None or not live.alive:
                    saved_cid = self._conversations.get(session_key)
                    resumed_freshly = bool(saved_cid)
                    live = await self._spawn_process(session_key=session_key, resume_conversation_id=saved_cid)
                    self._processes[session_key] = live

                try:
                    result = await self._execute_turn_on_process(live, prompt, on_step=on_step)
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
                        result = await self._execute_turn_on_process(live, prompt, on_step=on_step)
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

    async def abort(self, session_key: str) -> bool:
        live = self._processes.pop(session_key, None)
        if live is None:
            return False
        await live.terminate()
        return True

    async def reset(self, session_key: str) -> None:
        await self.abort(session_key)
        if session_key in self._conversations:
            self._conversations.pop(session_key, None)
            self._save_sessions()

    async def shutdown(self) -> None:
        items = list(self._processes.items())
        self._processes.clear()
        for _, live in items:
            await live.close_gracefully(wait_timeout=3.0)
