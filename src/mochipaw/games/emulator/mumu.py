from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any


def is_windows_process_running(image_name: str) -> bool:
    """Check whether a Windows process (e.g. 'MAA.exe') is currently running."""
    if os.name != "nt":
        return False
    try:
        res = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return False
    target = f'"{image_name.lower()}"'
    for line in res.stdout.splitlines():
        if line.strip().lower().startswith(target):
            return True
    return False


class MuMuController:
    """Async controller for Netease MuMu Player 12."""

    def __init__(
        self,
        manager_path: str,
        main_path: str,
        index: int = 0,
        mock_mode: bool = False,
    ) -> None:
        self.manager_path = manager_path
        self.main_path = main_path
        self.index = index
        self.mock_mode = mock_mode
        self._mock_started = False

    async def get_info(self) -> dict[str, Any]:
        if self.mock_mode:
            return {
                "name": "ArkKnight (Mock)",
                "index": str(self.index),
                "is_android_started": self._mock_started,
                "is_process_started": self._mock_started,
                "adb_port": 16384,
            }
        if not Path(self.manager_path).is_file():
            return {"error": f"MuMuManager.exe not found at {self.manager_path}"}

        proc = await asyncio.create_subprocess_exec(
            self.manager_path,
            "info",
            "-v",
            str(self.index),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        text = stdout.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            err = stderr.decode("utf-8", errors="replace").strip()
            return {"error": f"MuMuManager info failed (rc={proc.returncode}): {err or text}"}
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"raw": text}

    async def start(self, package: str | None = None) -> dict[str, Any]:
        if self.mock_mode:
            self._mock_started = True
            return {"started": True, "mock": True, "package": package}

        if package and Path(self.main_path).is_file():
            cmd = [self.main_path, "-p", package, "-v", str(self.index)]
            subprocess.Popen(cmd, creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
            return {"started": True, "command": cmd}

        if Path(self.manager_path).is_file():
            args = [self.manager_path, "api", "-v", str(self.index), "launch_player"]
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20.0)
            return {
                "started": proc.returncode == 0,
                "stdout": stdout.decode("utf-8", errors="replace").strip(),
                "stderr": stderr.decode("utf-8", errors="replace").strip(),
            }

        raise FileNotFoundError(
            f"Neither MuMuNxMain.exe ({self.main_path}) nor MuMuManager.exe ({self.manager_path}) was found."
        )

    async def stop(self) -> dict[str, Any]:
        if self.mock_mode:
            self._mock_started = False
            return {"stopped": True, "mock": True}
        if not Path(self.manager_path).is_file():
            raise FileNotFoundError(f"MuMuManager.exe not found at {self.manager_path}")
        proc = await asyncio.create_subprocess_exec(
            self.manager_path,
            "api",
            "-v",
            str(self.index),
            "shutdown_player",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20.0)
        return {
            "stopped": proc.returncode == 0,
            "stdout": stdout.decode("utf-8", errors="replace").strip(),
            "stderr": stderr.decode("utf-8", errors="replace").strip(),
        }
