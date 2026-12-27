from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from mochipaw.bridge.process_utils import (
    build_subprocess_env,
    run_subprocess_capture,
    windows_no_window_kwargs,
)

logger = logging.getLogger(__name__)

# Agreed exit code telling the outer supervisor loop to respawn a fresh worker process.
EXIT_CODE_RESTART = 42
ENV_SUPERVISED = "MOCHIPAW_SUPERVISED"


@dataclass
class RestartNotice:
    trigger: str  # "restart" | "update"
    openid: str = ""
    group_openid: str | None = None
    user_id: int | None = None
    group_id: int | None = None
    prev_commit: str = ""
    target_commit: str = ""
    commits_summary: str = ""
    plugin_synced: bool = False
    deps_note: str = ""
    peer_notes: list[str] = field(default_factory=list)
    force: bool = False
    requested_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RestartNotice:
        raw_peers = data.get("peer_notes")
        peer_notes = [str(x).strip() for x in raw_peers if str(x).strip()] if isinstance(raw_peers, list) else []
        return cls(
            trigger=str(data.get("trigger") or "restart"),
            openid=str(data.get("openid") or ""),
            group_openid=data.get("group_openid") or None,
            user_id=int(data["user_id"]) if data.get("user_id") is not None else None,
            group_id=int(data["group_id"]) if data.get("group_id") is not None else None,
            prev_commit=str(data.get("prev_commit") or ""),
            target_commit=str(data.get("target_commit") or ""),
            commits_summary=str(data.get("commits_summary") or ""),
            plugin_synced=bool(data.get("plugin_synced", False)),
            deps_note=str(data.get("deps_note") or ""),
            peer_notes=peer_notes,
            force=bool(data.get("force", False)),
            requested_at=float(data.get("requested_at") or time.time()),
        )


def _notice_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / "restart_notice.json"


def save_restart_notice(data_dir: Path | str, notice: RestartNotice) -> Path:
    path = _notice_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(notice.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path


def pop_restart_notice(data_dir: Path | str) -> RestartNotice | None:
    path = _notice_path(data_dir)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        notice = RestartNotice.from_dict(raw) if isinstance(raw, dict) else None
    except Exception as exc:
        logger.warning("Failed to parse restart notice %s: %s", path, exc)
        notice = None
    try:
        path.unlink(missing_ok=True)
    except Exception:
        pass
    return notice


# ---------------- Managed child PID tracking & post-restart cleanup ----------------


def _pids_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / "managed_pids.json"


def _load_managed_pids(data_dir: Path | str) -> list[dict[str, Any]]:
    path = _pids_path(data_dir)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return [x for x in data if isinstance(x, dict) and isinstance(x.get("pid"), int)] if isinstance(data, list) else []
    except Exception:
        return []


def _save_managed_pids(data_dir: Path | str, items: list[dict[str, Any]]) -> None:
    path = _pids_path(data_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items[-32:], ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as exc:
        logger.debug("Failed to persist managed_pids.json: %s", exc)


def record_managed_pid(data_dir: Path | str, pid: int | None, kind: str = "agy") -> None:
    if not pid or pid <= 0:
        return
    items = [x for x in _load_managed_pids(data_dir) if x.get("pid") != pid]
    items.append({"pid": int(pid), "kind": kind, "owner_pid": os.getpid(), "ts": time.time()})
    _save_managed_pids(data_dir, items)


def remove_managed_pid(data_dir: Path | str, pid: int | None) -> None:
    if not pid:
        return
    items = _load_managed_pids(data_dir)
    filtered = [x for x in items if x.get("pid") != pid]
    if len(filtered) != len(items):
        _save_managed_pids(data_dir, filtered)


def _get_process_image_name(pid: int) -> str | None:
    if pid <= 0 or pid == os.getpid():
        return None
    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=4.0,
                stdin=subprocess.DEVNULL,
                **windows_no_window_kwargs(),
            )
            for line in (proc.stdout or "").splitlines():
                line = line.strip()
                if line.startswith('"') and '","' in line:
                    img = line.split('","', 1)[0].strip('"')
                    return img.lower()
        except Exception:
            return None
        return None
    try:
        os.kill(pid, 0)
        return "running"
    except OSError:
        return None


def cleanup_stale_managed_pids(data_dir: Path | str) -> list[int]:
    """Clean up orphaned agy/MCP child processes recorded by a prior agy-qq instance."""
    items = _load_managed_pids(data_dir)
    if not items:
        return []
    cleaned: list[int] = []
    remaining: list[dict[str, Any]] = []
    my_pid = os.getpid()

    for entry in items:
        pid = int(entry.get("pid") or 0)
        owner = int(entry.get("owner_pid") or 0)
        kind = str(entry.get("kind") or "agy").lower()
        if pid <= 0 or pid == my_pid:
            continue
        if owner == my_pid:
            remaining.append(entry)
            continue
        img = _get_process_image_name(pid)
        if not img:
            continue
        # Only terminate processes whose image matches what we spawned (never touch unrelated apps)
        allowed_img = (
            os.name != "nt"
            or (kind == "agy" and "agy" in img)
            or (kind == "dsh" and ("node" in img or "dsh" in img))
            or (kind in ("mcp", "worker") and "python" in img)
        )
        if not allowed_img:
            continue
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    timeout=5.0,
                    **windows_no_window_kwargs(),
                )
            else:
                os.kill(pid, 15)
            cleaned.append(pid)
            logger.info("Cleaned up stale managed %s child PID=%d from prior session.", kind, pid)
        except Exception as exc:
            logger.debug("Failed to clean stale PID=%d: %s", pid, exc)

    _save_managed_pids(data_dir, remaining)
    return cleaned


# ---------------- Git self-update & dependency sync ----------------


def find_git_repo_root(start_dir: Path | str | None = None) -> Path | None:
    cur = Path(start_dir or Path.cwd()).resolve()
    for cand in (cur, *cur.parents):
        if (cand / ".git").exists():
            return cand
    pkg_root = Path(__file__).resolve().parents[3]
    if (pkg_root / ".git").exists():
        return pkg_root
    return None


def _build_git_env(proxy_url: str = "auto") -> dict[str, str]:
    env = build_subprocess_env(proxy_url=proxy_url)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("PYTHONUTF8", "1")
    if os.name == "nt":
        # OpenSSH sessions set SHELL=powershell.exe, which breaks MSYS ssh.exe ProxyCommand (`exec ...`)
        shell_val = (env.get("SHELL") or "").lower()
        if any(tok in shell_val for tok in ("powershell", "pwsh", "cmd.exe")):
            env.pop("SHELL", None)
        if not env.get("GIT_SSH_COMMAND"):
            git_ssh = Path(r"C:\Program Files\Git\usr\bin\ssh.exe")
            if git_ssh.is_file():
                env["GIT_SSH_COMMAND"] = '"C:/Program Files/Git/usr/bin/ssh.exe" -o BatchMode=yes -o ConnectTimeout=15'
    return env


def get_git_head_info(repo_dir: Path | str | None = None) -> tuple[str, str]:
    """Return (short_commit, oneline_summary) for the current git repository, or ('unknown', '')."""
    root = find_git_repo_root(repo_dir)
    if root is None:
        return "unknown", ""
    try:
        r_hash = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=5.0,
            **windows_no_window_kwargs(),
        )
        r_line = subprocess.run(
            ["git", "-C", str(root), "log", "-1", "--oneline"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=5.0,
            **windows_no_window_kwargs(),
        )
        short_h = (r_hash.stdout or "").strip() if r_hash.returncode == 0 else "unknown"
        oneline = (r_line.stdout or "").strip() if r_line.returncode == 0 else short_h
        return short_h or "unknown", oneline
    except Exception:
        return "unknown", ""


@dataclass
class GitUpdateResult:
    ok: bool
    updated: bool
    old_commit: str = ""
    new_commit: str = ""
    new_oneline: str = ""
    changed_files: list[str] = field(default_factory=list)
    commits_summary: str = ""
    deps_changed: bool = False
    error_output: str = ""


def _parse_pyproject_runtime_deps(toml_text: str) -> tuple[str, tuple[str, ...]] | None:
    """Extract (requires_python, sorted runtime dependencies) from pyproject.toml text."""
    try:
        data = tomllib.loads(toml_text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    project = data.get("project")
    if not isinstance(project, dict):
        return None
    requires_python = str(project.get("requires-python") or "").strip()
    raw_deps = project.get("dependencies")
    if raw_deps is None:
        deps_list: list[str] = []
    elif isinstance(raw_deps, list) and all(isinstance(d, str) for d in raw_deps):
        deps_list = raw_deps
    else:
        return None
    normalized = tuple(sorted(d.strip() for d in deps_list if d.strip()))
    return requires_python, normalized


async def _did_dependencies_change(
    root: Path,
    old_commit: str,
    new_commit: str,
    changed_files: list[str],
    *,
    env: dict[str, str],
) -> bool:
    """Return True only when actual dependency specs or lockfiles changed between commits."""
    if any(Path(f).name in ("uv.lock", "requirements.txt") for f in changed_files):
        return True
    pyproject_files = [f for f in changed_files if Path(f).name == "pyproject.toml"]
    if not pyproject_files:
        return False
    if not old_commit or old_commit == "unknown" or not new_commit or new_commit == "unknown":
        return True

    for rel_path in pyproject_files:
        git_path = Path(rel_path).as_posix()
        rc_old, out_old, _ = await run_subprocess_capture(
            ["git", "show", f"{old_commit}:{git_path}"],
            cwd=root,
            env=env,
            timeout=15.0,
        )
        rc_new, out_new, _ = await run_subprocess_capture(
            ["git", "show", f"{new_commit}:{git_path}"],
            cwd=root,
            env=env,
            timeout=15.0,
        )
        if rc_old != 0 or rc_new != 0:
            return True
        old_parsed = _parse_pyproject_runtime_deps(out_old)
        new_parsed = _parse_pyproject_runtime_deps(out_new)
        if old_parsed is None or new_parsed is None:
            return True
        if old_parsed != new_parsed:
            return True
    return False


async def run_git_pull_ff_only(
    repo_dir: Path | str,
    *,
    proxy_url: str = "auto",
    timeout: float = 60.0,
) -> GitUpdateResult:
    """Safely run `git pull --ff-only` without overwriting local tracked modifications."""
    root = find_git_repo_root(repo_dir)
    if root is None:
        return GitUpdateResult(ok=False, updated=False, error_output=f"未找到 Git 仓库目录：{repo_dir}")

    env = _build_git_env(proxy_url=proxy_url)

    # 1. Refuse if tracked files have uncommitted local modifications
    rc_st, out_st, err_st = await run_subprocess_capture(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=root,
        env=env,
        timeout=15.0,
    )
    if rc_st != 0:
        return GitUpdateResult(ok=False, updated=False, error_output=err_st or out_st or f"git status failed (rc={rc_st})")
    if out_st.strip():
        return GitUpdateResult(
            ok=False,
            updated=False,
            error_output=f"检测到本地存在未提交改动，已中止拉取（不会强行覆盖）：\n{out_st[:800]}",
        )

    old_commit, old_oneline = get_git_head_info(root)

    # 2. Fast-forward only pull
    rc_pull, out_pull, err_pull = await run_subprocess_capture(
        ["git", "pull", "--ff-only"],
        cwd=root,
        env=env,
        timeout=timeout,
    )
    if rc_pull != 0:
        combined = "\n".join(p for p in (out_pull, err_pull) if p).strip()
        return GitUpdateResult(
            ok=False,
            updated=False,
            old_commit=old_commit,
            new_commit=old_commit,
            new_oneline=old_oneline,
            error_output=combined or f"git pull --ff-only failed (rc={rc_pull})",
        )

    new_commit, new_oneline = get_git_head_info(root)
    if new_commit == old_commit:
        return GitUpdateResult(
            ok=True,
            updated=False,
            old_commit=old_commit,
            new_commit=new_commit,
            new_oneline=new_oneline,
        )

    # 3. Inspect changed files & commit log between old and new
    changed_files: list[str] = []
    commits_summary = ""
    if old_commit and old_commit != "unknown":
        rc_diff, out_diff, _ = await run_subprocess_capture(
            ["git", "diff", "--name-only", f"{old_commit}..{new_commit}"],
            cwd=root,
            env=env,
            timeout=15.0,
        )
        if rc_diff == 0 and out_diff:
            changed_files = [ln.strip() for ln in out_diff.splitlines() if ln.strip()]

        rc_log, out_log, _ = await run_subprocess_capture(
            ["git", "log", "--oneline", "-n", "10", f"{old_commit}..{new_commit}"],
            cwd=root,
            env=env,
            timeout=15.0,
        )
        if rc_log == 0 and out_log:
            commits_summary = out_log

    deps_changed = await _did_dependencies_change(
        root,
        old_commit,
        new_commit,
        changed_files,
        env=env,
    )
    return GitUpdateResult(
        ok=True,
        updated=True,
        old_commit=old_commit,
        new_commit=new_commit,
        new_oneline=new_oneline,
        changed_files=changed_files,
        commits_summary=commits_summary,
        deps_changed=deps_changed,
    )


async def sync_dependencies_if_needed(
    repo_dir: Path | str,
    *,
    proxy_url: str = "auto",
    timeout: float = 120.0,
) -> tuple[bool, str]:
    """Sync runtime dependencies into the active interpreter; safe for standard venvs on Windows."""
    root = Path(repo_dir).resolve()
    env = _build_git_env(proxy_url=proxy_url)

    install_args: list[str] = []
    pyproject_path = root / "pyproject.toml"
    req_path = root / "requirements.txt"
    parsed_pyproject: tuple[str, tuple[str, ...]] | None = None
    if pyproject_path.is_file():
        try:
            parsed_pyproject = _parse_pyproject_runtime_deps(pyproject_path.read_text(encoding="utf-8-sig"))
        except Exception:
            parsed_pyproject = None
    if parsed_pyproject is not None:
        install_args.extend(parsed_pyproject[1])
    if req_path.is_file():
        install_args.extend(["-r", str(req_path)])

    if pyproject_path.is_file() and parsed_pyproject is not None and not install_args:
        return True, "依赖清单未包含运行时第三方依赖，无需同步。"

    uv_bin = shutil.which("uv")
    attempts: list[tuple[str, list[str]]] = []
    if install_args:
        if uv_bin:
            uv_cmd = [uv_bin, "pip", "install", "--python", sys.executable]
            if os.name == "nt":
                uv_cmd.append("--link-mode=copy")
            uv_cmd.extend(install_args)
            attempts.append(("uv pip", uv_cmd))
        attempts.append(
            (
                "pip",
                [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", *install_args],
            )
        )
    elif uv_bin:
        attempts.append(("uv sync", [uv_bin, "sync", "--no-dev"]))
    else:
        return False, "检测到依赖清单变更，未能解析依赖列表且本机未找到 uv，请按需手动同步。"

    last_detail = ""
    for label, cmd in attempts:
        rc, out, err = await run_subprocess_capture(cmd, cwd=root, env=env, timeout=timeout)
        if rc == 0:
            if label == "uv sync":
                return True, "依赖清单已通过 uv sync 自动同步完成。"
            return True, f"运行时依赖已通过 {label} 自动同步完成。"
        last_detail = (err or out or f"exit={rc}").strip()

    detail = (last_detail or "unknown error")[:240]
    return False, f"检测到依赖清单变更，自动同步失败（{detail}），请按需手动同步。"


def is_running_under_supervisor() -> bool:
    return os.environ.get(ENV_SUPERVISED, "").strip() == "1"


def spawn_detached_relaunch(
    argv: list[str],
    *,
    cwd: Path | str | None = None,
    delay_seconds: float = 2.0,
) -> bool:
    """Fallback self-relaunch when worker was started without the built-in supervisor."""
    workdir = str(Path(cwd or Path.cwd()).resolve())
    helper_code = (
        "import os, subprocess, sys, time; "
        f"time.sleep({max(0.5, float(delay_seconds)):.2f}); "
        "kw = {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)} if os.name == 'nt' else {}; "
        f"subprocess.Popen({argv!r}, cwd={workdir!r}, **kw)"
    )
    cmd = [sys.executable, "-c", helper_code]
    kwargs: dict[str, Any] = {
        "cwd": workdir,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **kwargs)
        return True
    except Exception as exc:
        logger.warning("Failed to spawn detached relaunch helper: %s", exc)
        return False
