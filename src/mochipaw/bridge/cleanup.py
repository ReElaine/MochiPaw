"""Lightweight time + capacity rolling cleanup for temporary runtime directories."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Callable, Iterable

from mochipaw.config import AppConfig

logger = logging.getLogger(__name__)

_FAILURE_SCREENSHOT_KEYWORDS: tuple[str, ...] = ("fail", "error", "err", "settlement", "crash")


def is_failure_screenshot(name: str) -> bool:
    """Return True if a screenshot filename looks like a failure or settlement capture."""
    low = (name or "").lower()
    return any(kw in low for kw in _FAILURE_SCREENSHOT_KEYWORDS)


def cleanup_temp_directory(
    directory: Path | str,
    *,
    max_age_days: float = 0.0,
    max_total_bytes: int = 0,
    skip_names: Iterable[str] = (),
    retention_days_for_file: Callable[[Path], float] | None = None,
    recent_grace_seconds: float = 60.0,
    now: float | None = None,
) -> dict[str, int]:
    """Prune expired and over-quota regular files inside `directory` (non-recursive, no symlinks).

    - Skips any filename in `skip_names` (case-insensitive, e.g. active `mochipaw.log`).
    - Skips files modified within `recent_grace_seconds` to avoid racing with in-flight writes.
    - Never follows symlinks and never traverses subdirectories.
    """
    target = Path(directory)
    if not target.is_dir():
        return {"deleted_files": 0, "freed_bytes": 0, "remaining_files": 0, "remaining_bytes": 0}

    cur_ts = time.time() if now is None else float(now)
    grace = max(0.0, float(recent_grace_seconds))
    skip_lower = {str(n).strip().lower() for n in skip_names if str(n).strip()}

    entries: list[tuple[Path, float, int]] = []
    skipped_bytes = 0
    skipped_files = 0
    try:
        for p in target.iterdir():
            if p.is_symlink() or not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if p.name.lower() in skip_lower or (grace > 0.0 and (cur_ts - st.st_mtime) < grace):
                skipped_files += 1
                skipped_bytes += int(st.st_size)
                continue
            entries.append((p, float(st.st_mtime), int(st.st_size)))
    except OSError as exc:
        logger.debug("Temp cleanup scan skipped for %s: %s", target, exc)
        return {"deleted_files": 0, "freed_bytes": 0, "remaining_files": 0, "remaining_bytes": 0}

    deleted_files = 0
    freed_bytes = 0
    survivors: list[tuple[Path, float, int]] = []

    # Pass 1: age-based expiry
    for p, mtime, size in entries:
        eff_days = (
            float(retention_days_for_file(p))
            if retention_days_for_file is not None
            else float(max_age_days)
        )
        if eff_days > 0.0 and (cur_ts - mtime) > (eff_days * 86400.0):
            try:
                p.unlink()
                deleted_files += 1
                freed_bytes += size
                continue
            except OSError:
                pass
        survivors.append((p, mtime, size))

    # Pass 2: capacity-based LRU (oldest mtime first)
    cap_bytes = max(0, int(max_total_bytes))
    remaining_bytes = skipped_bytes + sum(size for _, _, size in survivors)
    if cap_bytes > 0 and remaining_bytes > cap_bytes:
        survivors.sort(key=lambda item: item[1])  # oldest first
        kept: list[tuple[Path, float, int]] = []
        for p, mtime, size in survivors:
            if remaining_bytes > cap_bytes:
                try:
                    p.unlink()
                    deleted_files += 1
                    freed_bytes += size
                    remaining_bytes -= size
                    continue
                except OSError:
                    pass
            kept.append((p, mtime, size))
        survivors = kept

    return {
        "deleted_files": deleted_files,
        "freed_bytes": freed_bytes,
        "remaining_files": skipped_files + len(survivors),
        "remaining_bytes": remaining_bytes,
    }


def run_runtime_temp_cleanup(config: AppConfig, *, now: float | None = None) -> dict[str, dict[str, int]]:
    """Run rolling cleanup across inbound media, screenshots, and rotated logs only."""
    rt = config.runtime
    if not rt.cleanup_enabled:
        return {}

    summary: dict[str, dict[str, int]] = {}
    summary["inbound"] = cleanup_temp_directory(
        config.qq_official.inbound_media_dir,
        max_age_days=max(0, int(rt.inbound_retention_days)),
        max_total_bytes=max(0, int(rt.inbound_max_mb)) * 1024 * 1024,
        now=now,
    )

    normal_shot_days = max(0, int(rt.screenshot_retention_days))
    fail_shot_days = max(normal_shot_days, int(rt.screenshot_failure_retention_days))
    summary["screenshots"] = cleanup_temp_directory(
        rt.screenshot_dir,
        max_age_days=normal_shot_days,
        max_total_bytes=max(0, int(rt.screenshot_max_mb)) * 1024 * 1024,
        retention_days_for_file=lambda p: float(fail_shot_days if is_failure_screenshot(p.name) else normal_shot_days),
        now=now,
    )

    log_dirs: list[Path] = [Path(rt.data_dir) / "logs"]
    state_log = rt.effective_state_dir() / "logs"
    if state_log.resolve() != log_dirs[0].resolve():
        log_dirs.append(state_log)
    log_deleted = 0
    log_freed = 0
    log_rem_files = 0
    log_rem_bytes = 0
    for ldir in log_dirs:
        res = cleanup_temp_directory(
            ldir,
            max_age_days=max(0, int(rt.log_retention_days)),
            max_total_bytes=max(0, int(rt.log_max_mb)) * 1024 * 1024,
            skip_names=("mochipaw.log",),
            now=now,
        )
        log_deleted += res["deleted_files"]
        log_freed += res["freed_bytes"]
        log_rem_files += res["remaining_files"]
        log_rem_bytes += res["remaining_bytes"]
    summary["logs"] = {
        "deleted_files": log_deleted,
        "freed_bytes": log_freed,
        "remaining_files": log_rem_files,
        "remaining_bytes": log_rem_bytes,
    }

    total_deleted = sum(v["deleted_files"] for v in summary.values())
    total_freed = sum(v["freed_bytes"] for v in summary.values())
    if total_deleted > 0:
        logger.info(
            "Runtime temp cleanup removed %d file(s), freed %.2f MB (inbound=%d, screenshots=%d, logs=%d).",
            total_deleted,
            total_freed / (1024 * 1024),
            summary["inbound"]["deleted_files"],
            summary["screenshots"]["deleted_files"],
            summary["logs"]["deleted_files"],
        )
    return summary
