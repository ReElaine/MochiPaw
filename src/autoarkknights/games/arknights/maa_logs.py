from __future__ import annotations

import re
from pathlib import Path
from typing import Any


_ERROR_PATTERN = re.compile(r"(\[ERR\]|SubTaskError|TaskChainError|任务出错|加载失败|error\s*126|failed)", re.IGNORECASE)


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
