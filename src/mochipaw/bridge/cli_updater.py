from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from mochipaw.bridge.acp_runner import (
    build_subprocess_env,
    resolve_agy_binary,
    resolve_codex_base_command,
    resolve_dsh_base_command,
    windows_no_window_kwargs,
)
from mochipaw.bridge.codex_app_server import detect_codex_install_kind
from mochipaw.bridge.lifecycle import _build_git_env, find_git_repo_root, get_git_head_info
from mochipaw.config import AcpBridgeConfig

logger = logging.getLogger(__name__)

DEFAULT_AGY_CHANGELOG_URL = "https://antigravity.google/docs/changelog.md"
DEFAULT_DSH_PACKAGE = "@deepseek-ai/dsh"
DEFAULT_DSH_REGISTRY_TAGS_URL = "https://registry.npmjs.org/-/package/@deepseek-ai/dsh/dist-tags"
DEFAULT_CODEX_PACKAGE = "@openai/codex"
DEFAULT_CODEX_REGISTRY_TAGS_URL = "https://registry.npmjs.org/-/package/@openai/codex/dist-tags"

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SEMVER_RE = re.compile(r"(?:^|[^0-9A-Za-z._-])v?(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)(?:\+[0-9A-Za-z.-]+)?")


@dataclass
class CliCheckResult:
    tool: str  # "agy" | "dsh" | "codex"
    installed: bool
    executable: str = ""
    local_version: str = ""
    latest_version: str = ""
    has_update: bool | None = None
    extra_tags: dict[str, str] = field(default_factory=dict)
    note: str = ""
    error: str = ""

    @property
    def display_name(self) -> str:
        if self.tool == "dsh":
            return "DSH (@deepseek-ai/dsh)"
        if self.tool == "codex":
            return "Codex (@openai/codex)"
        return "AGY (Antigravity CLI)"


@dataclass
class CliUpdateResult:
    tool: str  # "agy" | "dsh" | "codex"
    ok: bool
    updated: bool
    old_version: str = ""
    new_version: str = ""
    output: str = ""
    error: str = ""

    @property
    def display_name(self) -> str:
        if self.tool == "dsh":
            return "DSH"
        if self.tool == "codex":
            return "Codex"
        return "AGY"


def extract_version_string(raw: str) -> str:
    """Strip ANSI escape codes and extract the first SemVer token."""
    cleaned = _ANSI_RE.sub("", raw or "").strip()
    if not cleaned:
        return ""
    m = _SEMVER_RE.search(cleaned)
    return m.group(1) if m else ""


def _parse_semver(ver: str) -> tuple[tuple[int, int, int], tuple[str, ...]] | None:
    s = (ver or "").strip().lstrip("vV").split("+", 1)[0]
    if not s:
        return None
    if "-" in s:
        core_str, pre_str = s.split("-", 1)
        pre_parts = tuple(p for p in pre_str.split(".") if p)
    else:
        core_str = s
        pre_parts = ()
    nums = core_str.split(".")
    if len(nums) != 3 or not all(n.isdigit() for n in nums):
        return None
    return (int(nums[0]), int(nums[1]), int(nums[2])), pre_parts


def compare_versions(local: str, remote: str) -> int:
    """Compare two SemVer strings (-1 if local < remote, 0 if equal, 1 if local > remote)."""
    pa = _parse_semver(local)
    pb = _parse_semver(remote)
    if pa is None or pb is None:
        la = (local or "").strip()
        rb = (remote or "").strip()
        return -1 if la < rb else (1 if la > rb else 0)

    core_a, pre_a = pa
    core_b, pre_b = pb
    if core_a != core_b:
        return -1 if core_a < core_b else 1

    # No prerelease > has prerelease (e.g. 0.2.2 > 0.2.2-rc.5)
    if not pre_a and not pre_b:
        return 0
    if not pre_a:
        return 1
    if not pre_b:
        return -1

    for ida, idb in zip(pre_a, pre_b):
        if ida == idb:
            continue
        a_num, b_num = ida.isdigit(), idb.isdigit()
        if a_num and b_num:
            return -1 if int(ida) < int(idb) else 1
        # Numeric identifiers have lower precedence than non-numeric
        if a_num != b_num:
            return -1 if a_num else 1
        return -1 if ida < idb else 1

    if len(pre_a) != len(pre_b):
        return -1 if len(pre_a) < len(pre_b) else 1
    return 0


def parse_agy_changelog_latest(markdown_text: str) -> str:
    """Extract the newest CLI version from https://antigravity.google/docs/changelog.md."""
    text = markdown_text or ""
    m_head = re.search(r"(?im)^##\s+Antigravity\s+CLI\b.*$", text)
    if not m_head:
        return ""
    rest = text[m_head.end() :]
    m_next = re.search(r"(?m)^##\s+", rest)
    section = rest[: m_next.start()] if m_next else rest
    return extract_version_string(section)


def resolve_npm_command() -> list[str]:
    """Resolve npm executable argv safely on Windows (.cmd/.exe, never .ps1) and POSIX."""
    if os.name != "nt":
        return [shutil.which("npm") or "npm"]

    candidates: list[str] = []
    for name in ("npm.cmd", "npm.exe", "npm"):
        found = shutil.which(name)
        if found:
            p = Path(found)
            if p.suffix.lower() == ".ps1":
                sib = p.with_suffix(".cmd")
                if sib.is_file():
                    candidates.append(str(sib))
                    continue
            candidates.append(found)
    prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    default_cmd = Path(prog_files) / "nodejs" / "npm.cmd"
    if default_cmd.is_file():
        candidates.append(str(default_cmd))

    for cand in candidates:
        p = Path(cand)
        if not p.is_file():
            continue
        if p.suffix.lower() in (".cmd", ".bat"):
            return ["cmd.exe", "/c", str(p)]
        if p.suffix.lower() != ".ps1":
            return [str(p)]
    return ["cmd.exe", "/c", "npm.cmd"]


def _is_command_available(argv: list[str]) -> bool:
    if not argv or not str(argv[0] or "").strip():
        return False
    head = str(argv[0]).strip()
    head_ok = Path(head).is_file() or shutil.which(head) is not None
    if not head_ok:
        return False
    if Path(head).name.lower() == "cmd.exe" and len(argv) >= 3:
        target = str(argv[2]).strip()
        return bool(target and (Path(target).is_file() or shutil.which(target) is not None))
    return True


async def _run_subprocess_capture(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, str, str]:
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
        if os.name == "nt" and proc.pid:
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/F",
                    "/T",
                    "/PID",
                    str(proc.pid),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    **windows_no_window_kwargs(),
                )
                await asyncio.wait_for(killer.wait(), timeout=8.0)
            except Exception:
                pass
        try:
            proc.kill()
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except Exception:
            pass
        return 124, "", f"命令执行超时（>{timeout:.0f}s）：{' '.join(cmd)}"
    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8", errors="replace").strip(),
        stderr_b.decode("utf-8", errors="replace").strip(),
    )


async def _http_get_text(
    url: str,
    *,
    env: dict[str, str],
    timeout: float = 15.0,
) -> str:
    host = (urlparse(url).hostname or "").strip().lower()
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "trust_env": False,
    }
    if not is_loopback:
        proxy = (env.get("HTTPS_PROXY") or env.get("HTTP_PROXY") or "").strip()
        if proxy:
            kwargs["proxy"] = proxy
    async with httpx.AsyncClient(**kwargs) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.text


async def check_agy_update(
    config: AcpBridgeConfig,
    *,
    agy_bin_override: list[str] | None = None,
    changelog_url: str = DEFAULT_AGY_CHANGELOG_URL,
    timeout: float = 15.0,
) -> CliCheckResult:
    cmd_base = list(agy_bin_override) if agy_bin_override else [resolve_agy_binary(config.agy_bin)]
    installed = _is_command_available(cmd_base)
    exe_str = " ".join(cmd_base) if installed else str(cmd_base[0] if cmd_base else config.agy_bin)
    env = build_subprocess_env(proxy_url=config.proxy_url)

    local_ver = ""
    local_err = ""
    if installed:
        try:
            rc, out, err = await _run_subprocess_capture([*cmd_base, "--version"], env=env, timeout=12.0)
            local_ver = extract_version_string(out or err)
            if rc != 0 and not local_ver:
                local_err = (err or out or f"exit={rc}")[:200]
        except Exception as exc:
            local_err = f"{type(exc).__name__}: {exc}"

    latest_ver = ""
    remote_err = ""
    if changelog_url:
        try:
            md_text = await _http_get_text(changelog_url, env=env, timeout=timeout)
            latest_ver = parse_agy_changelog_latest(md_text)
            if not latest_ver:
                remote_err = "未能从官网 Changelog 解析出 AGY CLI 版本号"
        except Exception as exc:
            remote_err = f"拉取官网 Changelog 失败：{type(exc).__name__}"

    has_update: bool | None = None
    note = ""
    if local_ver and latest_ver:
        cmp_val = compare_versions(local_ver, latest_ver)
        has_update = cmp_val < 0
        if cmp_val > 0:
            note = f"本机已领先官网 Changelog（{local_ver} > {latest_ver}）"
    elif installed and local_ver and remote_err:
        note = f"{remote_err}（可发 /update agy 直接尝试官方自更新）"
    elif not installed:
        note = "未安装官方 AGY CLI"

    return CliCheckResult(
        tool="agy",
        installed=installed,
        executable=exe_str,
        local_version=local_ver,
        latest_version=latest_ver,
        has_update=has_update,
        note=note,
        error=local_err,
    )


async def check_dsh_update(
    config: AcpBridgeConfig,
    *,
    dsh_cmd_override: list[str] | None = None,
    npm_cmd_override: list[str] | None = None,
    package_name: str = DEFAULT_DSH_PACKAGE,
    registry_url: str = DEFAULT_DSH_REGISTRY_TAGS_URL,
    timeout: float = 20.0,
) -> CliCheckResult:
    cmd_base = list(dsh_cmd_override) if dsh_cmd_override else resolve_dsh_base_command(config.dsh_bin)
    installed = _is_command_available(cmd_base)
    exe_str = " ".join(cmd_base) if installed else str(config.dsh_bin or "dsh")
    env = build_subprocess_env(proxy_url=config.proxy_url)

    local_ver = ""
    local_err = ""
    if installed:
        try:
            rc, out, err = await _run_subprocess_capture([*cmd_base, "--version"], env=env, timeout=12.0)
            local_ver = extract_version_string(out or err)
            if rc != 0 and not local_ver:
                local_err = (err or out or f"exit={rc}")[:200]
        except Exception as exc:
            local_err = f"{type(exc).__name__}: {exc}"

    tags: dict[str, Any] = {}
    remote_err = ""
    npm_cmd = list(npm_cmd_override) if npm_cmd_override else resolve_npm_command()
    if _is_command_available(npm_cmd):
        try:
            rc_n, out_n, err_n = await _run_subprocess_capture(
                [*npm_cmd, "view", package_name, "dist-tags", "--json"],
                env=env,
                timeout=timeout,
            )
            if rc_n == 0 and out_n:
                parsed = json.loads(out_n)
                if isinstance(parsed, dict):
                    tags = parsed
            elif err_n or out_n:
                remote_err = (err_n or out_n).splitlines()[0][:180]
        except Exception as exc:
            remote_err = f"{type(exc).__name__}: {exc}"

    if not tags and registry_url:
        try:
            raw_json = await _http_get_text(registry_url, env=env, timeout=timeout)
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                tags = parsed
                remote_err = ""
        except Exception as exc:
            if not remote_err:
                remote_err = f"查询 npm registry 失败：{type(exc).__name__}"

    latest_ver = extract_version_string(str(tags.get("latest") or tags.get("next") or ""))
    extra_tags: dict[str, str] = {}
    for k in ("latest", "next", "alpha", "beta"):
        v = extract_version_string(str(tags.get(k) or ""))
        if v:
            extra_tags[k] = v

    has_update: bool | None = None
    note = ""
    if local_ver and latest_ver:
        cmp_val = compare_versions(local_ver, latest_ver)
        has_update = cmp_val < 0
        if cmp_val > 0:
            note = f"本机版本领先 latest（{local_ver} > {latest_ver}）"
    elif installed and local_ver and remote_err:
        note = remote_err
    elif not installed:
        note = "未安装官方 @deepseek-ai/dsh（管理员可发 /update dsh 安装）"

    return CliCheckResult(
        tool="dsh",
        installed=installed,
        executable=exe_str,
        local_version=local_ver,
        latest_version=latest_ver,
        has_update=has_update,
        extra_tags=extra_tags,
        note=note,
        error=local_err,
    )


async def check_codex_update(
    config: AcpBridgeConfig,
    *,
    codex_cmd_override: list[str] | None = None,
    npm_cmd_override: list[str] | None = None,
    package_name: str = DEFAULT_CODEX_PACKAGE,
    registry_url: str = DEFAULT_CODEX_REGISTRY_TAGS_URL,
    timeout: float = 20.0,
) -> CliCheckResult:
    cmd_base = list(codex_cmd_override) if codex_cmd_override else resolve_codex_base_command(config.codex_bin)
    installed = _is_command_available(cmd_base)
    exe_str = " ".join(cmd_base) if installed else str(config.codex_bin or "codex")
    install_kind = detect_codex_install_kind(exe_str) if installed else "npm"
    env = build_subprocess_env(proxy_url=config.proxy_url)

    local_ver = ""
    local_err = ""
    if installed:
        try:
            rc, out, err = await _run_subprocess_capture([*cmd_base, "--version"], env=env, timeout=12.0)
            local_ver = extract_version_string(out or err)
            if rc != 0 and not local_ver:
                local_err = (err or out or f"exit={rc}")[:200]
        except Exception as exc:
            local_err = f"{type(exc).__name__}: {exc}"

    tags: dict[str, Any] = {}
    remote_err = ""
    npm_cmd = list(npm_cmd_override) if npm_cmd_override else resolve_npm_command()
    if _is_command_available(npm_cmd):
        try:
            rc_n, out_n, err_n = await _run_subprocess_capture(
                [*npm_cmd, "view", package_name, "dist-tags", "--json"],
                env=env,
                timeout=timeout,
            )
            if rc_n == 0 and out_n:
                parsed = json.loads(out_n)
                if isinstance(parsed, dict):
                    tags = parsed
            elif err_n or out_n:
                remote_err = (err_n or out_n).splitlines()[0][:180]
        except Exception as exc:
            remote_err = f"{type(exc).__name__}: {exc}"

    if not tags and registry_url:
        try:
            raw_json = await _http_get_text(registry_url, env=env, timeout=timeout)
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                tags = parsed
                remote_err = ""
        except Exception as exc:
            if not remote_err:
                remote_err = f"查询 npm registry 失败：{type(exc).__name__}"

    latest_ver = extract_version_string(str(tags.get("latest") or tags.get("next") or ""))
    extra_tags: dict[str, str] = {}
    for k in ("latest", "next", "alpha", "beta"):
        v = extract_version_string(str(tags.get(k) or ""))
        if v:
            extra_tags[k] = v

    has_update: bool | None = None
    note = ""
    if local_ver and latest_ver:
        cmp_val = compare_versions(local_ver, latest_ver)
        has_update = cmp_val < 0
        if cmp_val > 0:
            note = f"本机版本领先 npm latest（{local_ver} > {latest_ver}）"
    elif installed and local_ver and remote_err:
        note = remote_err
    elif not installed:
        note = "未安装官方 Codex CLI（可安装 Codex 桌面版或管理员发 /update codex 用 npm 安装）"

    if installed and install_kind in ("msix", "desktop"):
        src_hint = "Microsoft Store / Codex 桌面端内置"
        note = f"{note}；{src_hint}" if note else src_hint

    return CliCheckResult(
        tool="codex",
        installed=installed,
        executable=exe_str,
        local_version=local_ver,
        latest_version=latest_ver,
        has_update=has_update,
        extra_tags=extra_tags,
        note=note,
        error=local_err,
    )


async def check_repo_update(
    repo_dir: Path | str | None,
    *,
    proxy_url: str = "auto",
    timeout: float = 15.0,
) -> dict[str, Any]:
    root = find_git_repo_root(repo_dir)
    if root is None:
        return {"ok": False, "has_update": None, "error": "未定位到 Git 仓库"}

    local_short, oneline = get_git_head_info(root)
    env = _build_git_env(proxy_url=proxy_url)

    rc_head, local_full, err_head = await _run_subprocess_capture(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        cwd=root,
        env=env,
        timeout=8.0,
    )
    if rc_head != 0 or not local_full:
        return {"ok": False, "local_short": local_short, "oneline": oneline, "has_update": None, "error": err_head}

    rc_up, upstream_full, _ = await _run_subprocess_capture(
        ["git", "-C", str(root), "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
        cwd=root,
        env=env,
        timeout=8.0,
    )
    if rc_up == 0 and "/" in upstream_full:
        remote_name, remote_branch = upstream_full.split("/", 1)
        remote_ref = f"refs/heads/{remote_branch}"
    else:
        remote_name = "origin"
        remote_ref = "HEAD"

    rc_ls, out_ls, err_ls = await _run_subprocess_capture(
        ["git", "-C", str(root), "ls-remote", remote_name, remote_ref],
        cwd=root,
        env=env,
        timeout=timeout,
    )
    if rc_ls != 0 or not out_ls.strip():
        return {
            "ok": False,
            "local_short": local_short,
            "oneline": oneline,
            "has_update": None,
            "error": (err_ls or "ls-remote 返回为空")[:180],
        }

    remote_full = out_ls.splitlines()[0].split()[0].strip()
    remote_short = remote_full[: len(local_short) if local_short and local_short != "unknown" else 7]
    return {
        "ok": True,
        "local_short": local_short,
        "remote_short": remote_short,
        "has_update": bool(remote_full and remote_full != local_full),
        "oneline": oneline,
        "error": "",
    }


async def update_agy_cli(
    config: AcpBridgeConfig,
    *,
    agy_bin_override: list[str] | None = None,
    timeout: float = 180.0,
) -> CliUpdateResult:
    cmd_base = list(agy_bin_override) if agy_bin_override else [resolve_agy_binary(config.agy_bin)]
    if not _is_command_available(cmd_base):
        return CliUpdateResult(
            tool="agy",
            ok=False,
            updated=False,
            error=f"未检测到官方 AGY CLI（{config.agy_bin}），请先安装并登录 agy。",
        )

    env = build_subprocess_env(proxy_url=config.proxy_url)
    _, old_out, old_err = await _run_subprocess_capture([*cmd_base, "--version"], env=env, timeout=12.0)
    old_ver = extract_version_string(old_out or old_err)

    rc, out, err = await _run_subprocess_capture([*cmd_base, "update"], env=env, timeout=timeout)
    combined = "\n".join(x for x in (out, err) if x).strip()
    if rc != 0:
        return CliUpdateResult(
            tool="agy",
            ok=False,
            updated=False,
            old_version=old_ver,
            output=combined[:600],
            error=combined[:400] or f"agy update exited with code {rc}",
        )

    _, new_out, new_err = await _run_subprocess_capture([*cmd_base, "--version"], env=env, timeout=12.0)
    new_ver = extract_version_string(new_out or new_err) or old_ver
    changed = bool(old_ver and new_ver and compare_versions(old_ver, new_ver) != 0)
    if not changed and any(tok in combined.lower() for tok in ("updated", "upgraded", "installed")):
        changed = "already" not in combined.lower() and "up to date" not in combined.lower()

    return CliUpdateResult(
        tool="agy",
        ok=True,
        updated=changed,
        old_version=old_ver,
        new_version=new_ver,
        output=combined[:600],
    )


async def update_dsh_cli(
    config: AcpBridgeConfig,
    *,
    dsh_cmd_override: list[str] | None = None,
    npm_cmd_override: list[str] | None = None,
    package_name: str = DEFAULT_DSH_PACKAGE,
    tag: str = "latest",
    timeout: float = 240.0,
) -> CliUpdateResult:
    cmd_base = list(dsh_cmd_override) if dsh_cmd_override else resolve_dsh_base_command(config.dsh_bin)
    env = build_subprocess_env(proxy_url=config.proxy_url)

    old_ver = ""
    if _is_command_available(cmd_base):
        _, old_out, old_err = await _run_subprocess_capture([*cmd_base, "--version"], env=env, timeout=12.0)
        old_ver = extract_version_string(old_out or old_err)

    npm_cmd = list(npm_cmd_override) if npm_cmd_override else resolve_npm_command()
    if not _is_command_available(npm_cmd):
        return CliUpdateResult(
            tool="dsh",
            ok=False,
            updated=False,
            old_version=old_ver,
            error="本机未检测到 npm，无法执行 npm install -g @deepseek-ai/dsh。",
        )

    spec = f"{package_name}@{tag}" if tag else package_name
    rc, out, err = await _run_subprocess_capture([*npm_cmd, "install", "-g", spec], env=env, timeout=timeout)
    combined = "\n".join(x for x in (out, err) if x).strip()
    if rc != 0:
        return CliUpdateResult(
            tool="dsh",
            ok=False,
            updated=False,
            old_version=old_ver,
            output=combined[:600],
            error=combined[:400] or f"npm install failed (exit={rc})",
        )

    post_cmd = list(dsh_cmd_override) if dsh_cmd_override else resolve_dsh_base_command(config.dsh_bin)
    new_ver = ""
    if _is_command_available(post_cmd):
        _, new_out, new_err = await _run_subprocess_capture([*post_cmd, "--version"], env=env, timeout=12.0)
        new_ver = extract_version_string(new_out or new_err)

    changed = (not old_ver and bool(new_ver)) or bool(
        old_ver and new_ver and compare_versions(old_ver, new_ver) != 0
    )
    return CliUpdateResult(
        tool="dsh",
        ok=True,
        updated=changed,
        old_version=old_ver,
        new_version=new_ver or old_ver,
        output=combined[:600],
    )


async def update_codex_cli(
    config: AcpBridgeConfig,
    *,
    codex_cmd_override: list[str] | None = None,
    npm_cmd_override: list[str] | None = None,
    package_name: str = DEFAULT_CODEX_PACKAGE,
    tag: str = "latest",
    timeout: float = 240.0,
) -> CliUpdateResult:
    cmd_base = list(codex_cmd_override) if codex_cmd_override else resolve_codex_base_command(config.codex_bin)
    installed = _is_command_available(cmd_base)
    env = build_subprocess_env(proxy_url=config.proxy_url)

    old_ver = ""
    if installed:
        try:
            _, old_out, old_err = await _run_subprocess_capture([*cmd_base, "--version"], env=env, timeout=12.0)
            old_ver = extract_version_string(old_out or old_err)
        except Exception:
            old_ver = ""

    install_kind = detect_codex_install_kind(" ".join(cmd_base)) if installed else "npm"
    if installed and codex_cmd_override is None and install_kind in ("msix", "desktop"):
        return CliUpdateResult(
            tool="codex",
            ok=True,
            updated=False,
            old_version=old_ver,
            new_version=old_ver,
            output="当前 Codex 由 Codex 桌面端 / Microsoft Store 管理，请通过 Codex 客户端或应用商店更新，避免与 npm 全局安装冲突。",
        )

    npm_cmd = list(npm_cmd_override) if npm_cmd_override else resolve_npm_command()
    if not _is_command_available(npm_cmd):
        return CliUpdateResult(
            tool="codex",
            ok=False,
            updated=False,
            old_version=old_ver,
            error="本机未检测到 npm，无法执行 npm install -g @openai/codex。",
        )

    spec = f"{package_name}@{tag}" if tag else package_name
    rc, out, err = await _run_subprocess_capture([*npm_cmd, "install", "-g", spec], env=env, timeout=timeout)
    combined = "\n".join(x for x in (out, err) if x).strip()
    if rc != 0:
        return CliUpdateResult(
            tool="codex",
            ok=False,
            updated=False,
            old_version=old_ver,
            output=combined[:600],
            error=combined[:400] or f"npm install failed (exit={rc})",
        )

    post_cmd = list(codex_cmd_override) if codex_cmd_override else resolve_codex_base_command(config.codex_bin)
    new_ver = ""
    if _is_command_available(post_cmd):
        _, new_out, new_err = await _run_subprocess_capture([*post_cmd, "--version"], env=env, timeout=12.0)
        new_ver = extract_version_string(new_out or new_err)

    changed = (not old_ver and bool(new_ver)) or bool(
        old_ver and new_ver and compare_versions(old_ver, new_ver) != 0
    )
    return CliUpdateResult(
        tool="codex",
        ok=True,
        updated=changed,
        old_version=old_ver,
        new_version=new_ver or old_ver,
        output=combined[:600],
    )


def format_cli_check_summary(
    results: list[CliCheckResult],
    *,
    repo_info: dict[str, Any] | None = None,
    app_version: str = "",
) -> str:
    lines: list[str] = ["🔍 版本与更新检查："]
    if repo_info is not None:
        local_s = repo_info.get("local_short") or "unknown"
        if repo_info.get("has_update") is True:
            lines.append(f"• MochiPaw (v{app_version}): {local_s} -> {repo_info.get('remote_short')} 🆕 有新提交（可发 /update）")
        elif repo_info.get("has_update") is False:
            lines.append(f"• MochiPaw (v{app_version}): {local_s} ✅ 已是最新")
        else:
            err_hint = f"（{repo_info['error']}）" if repo_info.get("error") else ""
            lines.append(f"• MochiPaw (v{app_version}): {local_s} ⚠️ 远端检测失败{err_hint}")

    updatable_cmds: list[str] = []
    for res in results:
        if not res.installed:
            latest_s = f" | npm 最新: {res.latest_version}" if res.latest_version else ""
            lines.append(f"• {res.display_name}: ❌ 未安装{latest_s}")
            if res.tool in ("dsh", "codex"):
                updatable_cmds.append(f"/update {res.tool}")
            continue

        cur_s = res.local_version or "未知版本"
        if res.has_update is True:
            lines.append(
                f"• {res.display_name}: {cur_s} -> {res.latest_version} 🆕 可更新（可发 /update {res.tool}）"
            )
            updatable_cmds.append(f"/update {res.tool}")
        elif res.has_update is False:
            extra = f"（{res.note}）" if res.note else ""
            lines.append(f"• {res.display_name}: {cur_s} ✅ 已是最新{extra}")
        else:
            extra = f"（{res.note or res.error}）" if (res.note or res.error) else ""
            lines.append(f"• {res.display_name}: {cur_s} ℹ️ {extra.strip('（）') or '未能比对远端版本'}")

        if res.tool in ("dsh", "codex") and res.extra_tags.get("alpha"):
            lines.append(f"  └ 预览版 tag alpha: {res.extra_tags['alpha']}")

    if updatable_cmds:
        lines.append("")
        lines.append("💡 一键更新：" + "  |  ".join(updatable_cmds) + "  |  /update cli")
    else:
        lines.append("")
        lines.append("💡 如需主动执行工具更新可发：/update agy  |  /update dsh  |  /update codex  |  /update cli")
    return "\n".join(lines)


def format_cli_update_summary(results: list[CliUpdateResult]) -> str:
    lines: list[str] = []
    for res in results:
        if not res.ok:
            lines.append(f"❌ {res.display_name} 更新失败：{res.error or res.output or '未知错误'}")
        elif res.updated:
            old_s = res.old_version or "未安装"
            new_s = res.new_version or "最新"
            lines.append(f"⬆️ {res.display_name} 已更新：{old_s} → {new_s}")
        else:
            cur_s = res.new_version or res.old_version or "未知版本"
            if res.tool == "codex" and "桌面端" in res.output:
                lines.append(f"ℹ️ {res.display_name} 当前版本：{cur_s}（{res.output}）")
            else:
                lines.append(f"✅ {res.display_name} 已是最新版本：{cur_s}")
    lines.append("💡 仅更新外部 Agent CLI（MochiPaw 与 QQ/MCP 无需重启）。")
    return "\n".join(lines)
