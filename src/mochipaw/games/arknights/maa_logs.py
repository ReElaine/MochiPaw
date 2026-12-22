from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


_ERROR_PATTERN = re.compile(r"(\[ERR\]|SubTaskError|TaskChainError|任务出错|加载失败|error\s*126|failed)", re.IGNORECASE)
_LOG_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})(?:\.\d+)?\]")
_START_TASK_RE = re.compile(r"开始任务[:：]\s*(.+)$")
_COMPLETE_TASK_RE = re.compile(r"完成任务[:：]\s*(.+)$")
_COMPLETE_CHAIN_RE = re.compile(r"Completed Task Chain:\s*([^,\r\n]+)")
_SKIP_TASK_RE = re.compile(r">\s*([^>\r\n]+?)\s*任务跳过")
_SELECT_STAGE_RE = re.compile(r"GetFightStage:.*?selected\s+(\S+)")
_POST_ACTIONS_RE = re.compile(r"Post actions:\s*(.+)$")
_SANITY_RE = re.compile(r"(理智将在.+)$")
_BENIGN_GUI_ERR_PATTERNS = (
    "Toast 通知不可用",
    "Toast notification",
)


def _strip_gui_log_prefix(line: str) -> str:
    """Extract the message body after MAA gui.log's `[ts][LVL][Comp] <tid> ` header."""
    m = re.search(r"<\d+>\s*(.*)$", line)
    if m:
        return m.group(1).strip()
    return line.strip()


def parse_gui_progress_line(line: str) -> str | None:
    """Convert a live `debug/gui.log` line into a compact real-time progress milestone (or None)."""
    raw = (line or "").strip()
    if not raw:
        return None
    if any(p in raw for p in _BENIGN_GUI_ERR_PATTERNS):
        return None
    body = _strip_gui_log_prefix(raw)
    m_start = _START_TASK_RE.search(body)
    if m_start:
        return f"开始任务: {m_start.group(1).strip()}"
    m_done = _COMPLETE_TASK_RE.search(body)
    if m_done:
        return f"完成任务: {m_done.group(1).strip()}"
    m_skip = _SKIP_TASK_RE.search(body)
    if m_skip:
        return f"跳过任务: {m_skip.group(1).strip()}"
    m_stage = _SELECT_STAGE_RE.search(body)
    if m_stage:
        return f"选中关卡: {m_stage.group(1).strip()}"
    if "[ERR]" in raw or _ERROR_PATTERN.search(body):
        return f"异常: {body[:140]}"
    return None


class MaaLogReader:
    """Compact reader and error analyzer for MAA debug/gui.log and debug/asst.log."""

    def __init__(self, maa_dir: str | Path) -> None:
        self.debug_dir = Path(maa_dir) / "debug"

    def read_logs(
        self,
        log_name: str = "both",
        tail_lines: int = 80,
        only_errors: bool = False,
        keyword: str | None = None,
    ) -> dict[str, Any]:
        targets: list[str]
        if log_name == "both":
            targets = ["gui.log", "asst.log"]
        elif log_name in ("gui.log", "asst.log"):
            targets = [log_name]
        else:
            raise ValueError("log_name must be 'gui.log', 'asst.log', or 'both'.")

        result: dict[str, Any] = {"debug_dir": str(self.debug_dir), "files": {}, "diagnostics": []}
        max_lines = max(10, min(300, int(tail_lines)))
        kw_lower = keyword.lower().strip() if keyword else None

        for fname in targets:
            fpath = self.debug_dir / fname
            if not fpath.is_file():
                result["files"][fname] = {"exists": False}
                continue

            # Read up to the last 2 MB to avoid excessive memory usage on huge logs
            size = fpath.stat().st_size
            read_bytes = min(size, 2 * 1024 * 1024)
            with fpath.open("rb") as fh:
                if size > read_bytes:
                    fh.seek(size - read_bytes)
                raw_text = fh.read().decode("utf-8", errors="replace")

            lines = raw_text.splitlines()
            filtered = []
            for line in lines:
                if only_errors and not _ERROR_PATTERN.search(line):
                    continue
                if kw_lower and kw_lower not in line.lower():
                    continue
                filtered.append(line[:400])

            tail = filtered[-max_lines:]
            result["files"][fname] = {
                "exists": True,
                "size_bytes": size,
                "matched_lines": len(filtered),
                "returned_lines": len(tail),
                "lines": tail,
            }

            joined = "\n".join(tail)
            if "external_renderer_ipc.dll" in joined:
                result["diagnostics"].append(
                    f"{fname} 包含 external_renderer_ipc.dll 加载失败记录（MuMu 增强截图组件异常，可检查 MuMu 路径/权限或改用 ADB 截图）。"
                )
            if "Roguelike" in joined and ("SubTaskError" in joined or "任务出错" in joined):
                result["diagnostics"].append(f"{fname} 检测到自动肉鸽相关报错，请核对肉鸽主题/开局配置或画面识别状态。")
            if "Adb" in joined and ("failed" in joined.lower() or "timeout" in joined.lower()):
                result["diagnostics"].append(f"{fname} 检测到 ADB 连接异常或超时。")

        return result

    def summarize_gui_run(
        self,
        since_dt: datetime | None = None,
        start_offset: int = 0,
    ) -> dict[str, Any]:
        """Parse newly appended debug/gui.log entries from a MAA.exe run into a structured summary."""
        gui_log = self.debug_dir / "gui.log"
        empty: dict[str, Any] = {
            "log_exists": False,
            "new_lines_count": 0,
            "started_tasks": [],
            "completed_tasks": [],
            "skipped_tasks": [],
            "selected_stages": [],
            "errors": [],
            "post_actions": "",
            "sanity_note": "",
            "completed_cleanly": False,
            "summary_text": "未找到 debug/gui.log，无法读取本次 MAA.exe 执行记录。",
        }
        if not gui_log.is_file():
            return empty

        size = gui_log.stat().st_size
        offset = start_offset if 0 <= start_offset <= size else 0
        # If reading from scratch on a huge file without offset, cap to last 2 MB
        if offset == 0 and size > 2 * 1024 * 1024:
            offset = size - 2 * 1024 * 1024

        with gui_log.open("rb") as fh:
            if offset > 0:
                fh.seek(offset)
            raw_text = fh.read().decode("utf-8", errors="replace")

        cutoff = (since_dt - timedelta(seconds=2)) if since_dt is not None else None
        selected_lines: list[str] = []
        keep_continuation = cutoff is None

        for line in raw_text.splitlines():
            ts_match = _LOG_TS_RE.match(line)
            if ts_match:
                if cutoff is not None:
                    try:
                        line_dt = datetime.strptime(ts_match.group(1), "%Y-%m-%d %H:%M:%S")
                        keep_continuation = line_dt >= cutoff
                    except ValueError:
                        keep_continuation = True
                else:
                    keep_continuation = True
            if keep_continuation:
                selected_lines.append(line)

        started_tasks: list[str] = []
        completed_tasks: list[str] = []
        completed_chains: list[str] = []
        skipped_tasks: list[str] = []
        selected_stages: list[str] = []
        errors: list[str] = []
        post_actions = ""
        sanity_note = ""
        post_action_shutdown = False
        last_skip_reason = ""

        for line in selected_lines:
            body = _strip_gui_log_prefix(line)
            if not body:
                continue

            if "周计划今日未勾选" in body or "今日未勾选" in body or "不在开放时间" in body:
                last_skip_reason = body

            m_start = _START_TASK_RE.search(body)
            if m_start:
                name = m_start.group(1).strip()
                if name:
                    started_tasks.append(name)

            m_done = _COMPLETE_TASK_RE.search(body)
            if m_done:
                name = m_done.group(1).strip()
                if name:
                    completed_tasks.append(name)

            m_chain = _COMPLETE_CHAIN_RE.search(body)
            if m_chain:
                cname = m_chain.group(1).strip()
                if cname:
                    completed_chains.append(cname)

            m_skip = _SKIP_TASK_RE.search(line)
            if m_skip:
                raw_skip = m_skip.group(1).strip()
                # Deduplicate "理智作战: 理智作战" -> "理智作战"
                parts = [p.strip() for p in re.split(r"[:：]", raw_skip, maxsplit=1) if p.strip()]
                label = parts[0] if (len(parts) == 2 and parts[0] == parts[1]) else raw_skip
                if last_skip_reason:
                    skipped_tasks.append(f"{label}（{last_skip_reason}）")
                    last_skip_reason = ""
                else:
                    skipped_tasks.append(label)

            m_stage = _SELECT_STAGE_RE.search(body)
            if m_stage:
                st = m_stage.group(1).strip().strip('"')
                if st and st not in selected_stages:
                    selected_stages.append(st)

            m_post = _POST_ACTIONS_RE.search(body)
            if m_post:
                post_actions = m_post.group(1).strip()

            if "RunPostActionsCoreAsync" in body:
                post_action_shutdown = True

            m_sanity = _SANITY_RE.search(body)
            if m_sanity:
                sanity_note = m_sanity.group(1).strip()

            is_err_line = (
                "[ERR]" in line
                or "任务出错" in body
                or "SubTaskError" in body
                or "TaskChainError" in body
                or "游戏掉线" in body
                or "连接失败" in body
            )
            if is_err_line and not any(b in line for b in _BENIGN_GUI_ERR_PATTERNS):
                clean_err = body[:220]
                if clean_err and clean_err not in errors:
                    errors.append(clean_err)

        if not completed_tasks and completed_chains:
            completed_tasks = completed_chains

        completed_cleanly = (not errors) and (bool(completed_tasks) or post_action_shutdown or bool(post_actions))

        parts_summary: list[str] = []
        if completed_tasks:
            parts_summary.append(f"已完成({len(completed_tasks)}): " + "、".join(completed_tasks))
        elif started_tasks:
            parts_summary.append(f"已启动({len(started_tasks)}): " + "、".join(started_tasks) + "（未检测到完成记录）")
        if selected_stages:
            parts_summary.append("选定关卡: " + "、".join(selected_stages))
        if skipped_tasks:
            parts_summary.append(f"跳过({len(skipped_tasks)}): " + "、".join(skipped_tasks[:6]))
        if sanity_note:
            parts_summary.append(sanity_note)
        if post_actions:
            parts_summary.append(f"完成后操作: {post_actions}")
        if errors:
            parts_summary.append("异常: " + "; ".join(errors[:3]))
        if not parts_summary:
            parts_summary.append("未在 gui.log 中检测到新增任务记录（可能未勾选任务或未开启自动开始）。")

        return {
            "log_exists": True,
            "new_lines_count": len(selected_lines),
            "started_tasks": started_tasks,
            "completed_tasks": completed_tasks,
            "skipped_tasks": skipped_tasks,
            "selected_stages": selected_stages,
            "errors": errors,
            "post_actions": post_actions,
            "sanity_note": sanity_note,
            "completed_cleanly": completed_cleanly,
            "summary_text": "；".join(parts_summary),
        }
