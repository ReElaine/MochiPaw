"""Controlled, path-jailed file operations strictly inside `runtime.shared_dir`.

Provides safe cross-bot file handoff via MochiPaw MCP tools so every agent backend
(AGY AppContainer, DSH workspace-write, Codex workspace-write) can exchange files
in `data/shared` without weakening OS sandboxes or granting full-disk access.
"""

from __future__ import annotations

import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from mochipaw.bot.qq_media import format_file_size, is_sensitive_outbound_path

DEFAULT_SHARED_READ_MAX_BYTES = 131_072  # 128 KiB
DEFAULT_SHARED_WRITE_MAX_BYTES = 5 * 1024 * 1024  # 5 MiB
DEFAULT_SHARED_LIST_MAX_ENTRIES = 200


class SharedFSError(ValueError):
    """Raised when a shared-directory operation violates containment or validation rules."""


def _check_no_symlink_components(root: Path, target: Path) -> None:
    """Reject symlinks on `root`, on every intermediate directory inside `root`, and on `target`."""
    if root.is_symlink():
        raise SharedFSError("共享目录不能为符号链接。")
    rel = target.relative_to(root)
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise SharedFSError(f"出于安全保护，禁止通过符号链接访问共享目录路径: {rel.as_posix()}")


def resolve_shared_path(
    shared_root: Path | str,
    rel_path: str = "",
    *,
    allow_root: bool = False,
    ensure_root: bool = False,
) -> tuple[Path, Path]:
    """Validate and resolve a path strictly inside `shared_root`.

    Returns `(resolved_root, resolved_target)`.
    """
    raw_root = str(shared_root or "").strip()
    if not raw_root:
        raise SharedFSError("未配置共享目录（runtime.shared_dir）。")
    root_path = Path(raw_root).expanduser()
    if ensure_root:
        root_path.mkdir(parents=True, exist_ok=True)
    if not root_path.exists():
        raise SharedFSError(f"共享目录不存在: {root_path}")
    if root_path.is_symlink() or not root_path.is_dir():
        raise SharedFSError(f"共享目录无效（非普通目录）: {root_path}")
    root = root_path.resolve()

    raw_rel = str(rel_path or "").replace("\x00", "").strip().strip('"').strip("'")
    if not raw_rel or raw_rel in (".", "./", ".\\"):
        if not allow_root:
            raise SharedFSError("请提供共享目录内的相对文件路径（例如 notes/plan.md）。")
        return root, root

    cand_in = Path(raw_rel)
    if any(part == ".." for part in cand_in.parts):
        raise SharedFSError(f"路径包含非法越界片段 '..'，已拦截: {raw_rel}")

    if cand_in.is_absolute():
        candidate = cand_in
    else:
        candidate = root / cand_in

    # Check lexical containment first before resolving (rejects absolute escapes immediately)
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise SharedFSError(f"无法解析共享目录路径 {raw_rel!r}: {exc}") from None

    if resolved == root:
        if not allow_root:
            raise SharedFSError("目标路径指向共享目录本身，请指定具体文件名。")
        return root, root

    if not resolved.is_relative_to(root):
        raise SharedFSError(f"路径超出共享目录范围，已拦截: {raw_rel}")

    # Verify lexical path (without following symlinks) contains no symlink components inside root
    lexical_candidate = candidate if cand_in.is_absolute() else (root / cand_in)
    try:
        lexical_candidate.relative_to(root)
    except ValueError:
        # e.g. absolute path using different case/un-normalized form on Windows; check resolved against root
        lexical_candidate = root / resolved.relative_to(root)
    _check_no_symlink_components(root, lexical_candidate)

    if not allow_root and is_sensitive_outbound_path(resolved):
        raise SharedFSError(f"出于安全保护，禁止读写敏感文件名: {resolved.name}")

    return root, resolved


def shared_list(
    shared_root: Path | str,
    subdir: str = "",
    *,
    max_entries: int = DEFAULT_SHARED_LIST_MAX_ENTRIES,
) -> dict[str, Any]:
    """List files and subdirectories inside `shared_root[/subdir]` (skips symlinks)."""
    root, target = resolve_shared_path(shared_root, subdir, allow_root=True, ensure_root=True)
    if not target.exists():
        raise SharedFSError(f"目录不存在: {subdir or '.'}")
    if not target.is_dir():
        raise SharedFSError(f"目标不是目录: {subdir}")

    cap = max(1, min(500, int(max_entries or DEFAULT_SHARED_LIST_MAX_ENTRIES)))
    entries: list[dict[str, Any]] = []
    truncated = False
    for p in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
        if p.is_symlink():
            continue
        if len(entries) >= cap:
            truncated = True
            break
        rel_str = p.relative_to(root).as_posix()
        try:
            st = p.stat()
            mtime_str = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            size_bytes = int(st.st_size) if p.is_file() else 0
        except OSError:
            mtime_str = ""
            size_bytes = 0
        item: dict[str, Any] = {
            "path": rel_str,
            "type": "dir" if p.is_dir() else "file",
            "modified_at": mtime_str,
        }
        if p.is_file():
            item["size_bytes"] = size_bytes
            item["size"] = format_file_size(size_bytes)
        entries.append(item)

    return {
        "shared_root": str(root),
        "subdir": target.relative_to(root).as_posix() if target != root else "",
        "entries": entries,
        "count": len(entries),
        "truncated": truncated,
    }


def shared_read(
    shared_root: Path | str,
    rel_path: str,
    *,
    max_bytes: int = DEFAULT_SHARED_READ_MAX_BYTES,
) -> dict[str, Any]:
    """Read a UTF-8 text file inside `shared_root`."""
    root, target = resolve_shared_path(shared_root, rel_path, allow_root=False, ensure_root=True)
    if not target.exists():
        raise SharedFSError(f"共享文件不存在: {rel_path}")
    if not target.is_file():
        raise SharedFSError(f"目标不是普通文件: {rel_path}")

    limit = max(256, min(1024 * 1024, int(max_bytes or DEFAULT_SHARED_READ_MAX_BYTES)))
    total_size = target.stat().st_size
    with target.open("rb") as fh:
        raw = fh.read(limit + 1)
    truncated = len(raw) > limit
    if truncated:
        raw = raw[:limit]
    if b"\x00" in raw:
        raise SharedFSError(f"目标为二进制文件，请改用支持二进制的工具或 qq_send_file 发送: {target.relative_to(root).as_posix()}")

    text = raw.decode("utf-8", errors="replace")
    return {
        "path": target.relative_to(root).as_posix(),
        "abs_path": str(target),
        "size_bytes": total_size,
        "size": format_file_size(total_size),
        "truncated": truncated,
        "content": text,
    }


def shared_write(
    shared_root: Path | str,
    rel_path: str,
    content: str,
    *,
    overwrite: bool = True,
    append: bool = False,
    max_bytes: int = DEFAULT_SHARED_WRITE_MAX_BYTES,
) -> dict[str, Any]:
    """Write or append UTF-8 text inside `shared_root` with atomic replace on full writes."""
    root, target = resolve_shared_path(shared_root, rel_path, allow_root=False, ensure_root=True)
    if target.exists() and target.is_dir():
        raise SharedFSError(f"目标是目录而非文件，无法写入: {rel_path}")
    if target.exists() and not overwrite and not append:
        raise SharedFSError(f"文件已存在且 overwrite=false: {target.relative_to(root).as_posix()}")

    payload = (content if content is not None else "").encode("utf-8")
    limit = max(1024, int(max_bytes or DEFAULT_SHARED_WRITE_MAX_BYTES))
    existing_size = target.stat().st_size if (append and target.is_file()) else 0
    if existing_size + len(payload) > limit:
        raise SharedFSError(
            f"写入内容超过共享文件上限（{format_file_size(existing_size + len(payload))} > {format_file_size(limit)}）。"
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    _check_no_symlink_components(root, target)

    if append:
        with target.open("ab") as fh:
            fh.write(payload)
    else:
        fd, tmp_name = tempfile.mkstemp(prefix=".shared_", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    final_size = target.stat().st_size
    return {
        "written": True,
        "path": target.relative_to(root).as_posix(),
        "abs_path": str(target),
        "mode": "append" if append else "write",
        "size_bytes": final_size,
        "size": format_file_size(final_size),
    }


def shared_delete(shared_root: Path | str, rel_path: str) -> dict[str, Any]:
    """Delete a single regular file inside `shared_root` (directories are rejected)."""
    root, target = resolve_shared_path(shared_root, rel_path, allow_root=False, ensure_root=False)
    if not target.exists():
        raise SharedFSError(f"共享文件不存在: {rel_path}")
    if not target.is_file():
        raise SharedFSError(f"仅允许删除单个普通文件，不能删除目录: {rel_path}")
    target.unlink()
    return {
        "deleted": True,
        "path": target.relative_to(root).as_posix(),
    }
