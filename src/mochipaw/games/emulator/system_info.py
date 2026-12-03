from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import os
from typing import Any


async def get_system_time_and_schedule(
    scheduled_task_name: str | None = "定时启动MAA",
    mock_mode: bool = False,
) -> dict[str, Any]:
    """Return accurate local time plus optional read-only Windows Scheduled Task status."""
    now = dt.datetime.now().astimezone()
    result: dict[str, Any] = {
        "local_iso": now.isoformat(timespec="seconds"),
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M:%S"),
        "weekday": now.strftime("%A"),
        "timezone": str(now.tzinfo),
    }

    if not scheduled_task_name:
        return result

    if mock_mode:
        next_run = (now + dt.timedelta(minutes=45)).replace(second=0, microsecond=0)
        result["scheduled_task"] = {
            "task_name": scheduled_task_name,
            "exists": True,
            "state": "Ready",
            "last_run_time": (now - dt.timedelta(hours=11)).isoformat(timespec="seconds"),
            "next_run_time": next_run.isoformat(timespec="seconds"),
            "minutes_until_next_run": 45.0,
            "mock": True,
        }
        return result

    if os.name != "nt":
        result["scheduled_task"] = {"task_name": scheduled_task_name, "exists": False, "note": "Non-Windows OS"}
        return result

    ps_script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$Name = $env:MOCHIPAW_TASK_NAME
$t = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue | Select-Object -First 1
if ($null -eq $t) {
    ConvertTo-Json @{ task_name = $Name; exists = $false } -Compress
    exit 0
}
$info = $t | Get-ScheduledTaskInfo
$out = [ordered]@{
    task_name = $t.TaskName
    exists = $true
    state = [string]$t.State
    last_run_time = if ($info.LastRunTime -and $info.LastRunTime.Year -gt 1900) { $info.LastRunTime.ToString('s') } else { $null }
    next_run_time = if ($info.NextRunTime -and $info.NextRunTime.Year -gt 1900) { $info.NextRunTime.ToString('s') } else { $null }
    last_task_result = $info.LastTaskResult
}
ConvertTo-Json -InputObject $out -Compress
"""
    encoded_cmd = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    env = dict(os.environ)
    env["MOCHIPAW_TASK_NAME"] = scheduled_task_name
    proc = await asyncio.create_subprocess_exec(
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-EncodedCommand",
        encoded_cmd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10.0)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        result["scheduled_task"] = {"task_name": scheduled_task_name, "error": "Scheduled task query timed out"}
        return result

    out_text = stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0 or not out_text:
        err_text = stderr.decode("utf-8", errors="replace").strip()
        result["scheduled_task"] = {"task_name": scheduled_task_name, "error": err_text or "Query failed"}
        return result

    try:
        info = json.loads(out_text)
        next_str = info.get("next_run_time")
        if next_str:
            try:
                next_dt = dt.datetime.fromisoformat(next_str).replace(tzinfo=now.tzinfo)
                info["minutes_until_next_run"] = round((next_dt - now).total_seconds() / 60.0, 1)
            except ValueError:
                pass
        result["scheduled_task"] = info
    except json.JSONDecodeError:
        result["scheduled_task"] = {"task_name": scheduled_task_name, "raw": out_text[:300]}
    return result
