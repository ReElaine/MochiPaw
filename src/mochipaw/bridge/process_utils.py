from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)


def windows_no_window_kwargs() -> dict[str, Any]:
    """Return subprocess kwargs suppressing console window popups on Windows."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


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


_HOST_RUNTIME_ENV_KEYS = frozenset({"ELECTRON_RUN_AS_NODE", "NODE_OPTIONS", "NODE_PATH"})


def build_subprocess_env(
    proxy_url: str = "auto",
    base_env: dict[str, str] | None = None,
    *,
    strip_host_runtime_env: bool = True,
) -> dict[str, str]:
    """Build subprocess environment with host-runtime stripping, proxy propagation, and loopback NO_PROXY."""
    env = dict(os.environ if base_env is None else base_env)
    if strip_host_runtime_env:
        for key in list(env.keys()):
            if key.upper() in _HOST_RUNTIME_ENV_KEYS:
                env.pop(key, None)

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


async def terminate_process_tree(
    proc: asyncio.subprocess.Process,
    *,
    graceful_timeout: float = 5.0,
    taskkill_timeout: float = 8.0,
    kill_timeout: float = 5.0,
) -> None:
    """Terminate an asyncio subprocess cleanly, escalating to Windows `taskkill /F /T` and `kill()`."""
    if proc.returncode is not None:
        return

    if graceful_timeout > 0:
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        except Exception as exc:
            logger.debug("Process terminate error for pid=%s: %s", proc.pid, exc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=graceful_timeout)
            return
        except asyncio.TimeoutError:
            pass

    if os.name == "nt" and proc.pid and proc.returncode is None:
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(proc.pid),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                **windows_no_window_kwargs(),
            )
            await asyncio.wait_for(killer.wait(), timeout=taskkill_timeout)
        except Exception as exc:
            logger.debug("taskkill fallback failed for pid=%s: %s", proc.pid, exc)

    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            return
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=kill_timeout)
        except Exception:
            pass


def terminate_process_tree_sync(pid: int | None) -> None:
    """Best-effort non-blocking Windows process-tree kill for synchronous cancel hooks."""
    if os.name != "nt" or not pid or pid <= 0:
        return
    try:
        subprocess.Popen(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **windows_no_window_kwargs(),
        )
    except Exception:
        pass


async def run_subprocess_capture(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, str, str]:
    """Run a subprocess asynchronously and return `(returncode, stdout, stderr)` with timeout tree kill."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **windows_no_window_kwargs(),
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await terminate_process_tree(proc, graceful_timeout=0.0, taskkill_timeout=8.0, kill_timeout=5.0)
        return 124, "", f"命令执行超时（>{timeout:.0f}s）：{' '.join(cmd)}"
    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8", errors="replace").strip(),
        stderr_b.decode("utf-8", errors="replace").strip(),
    )
