from __future__ import annotations

import asyncio
import base64
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class OCRItem:
    text: str
    x: int  # 0..1000 normalized center X
    y: int  # 0..1000 normalized center Y
    bbox_norm: list[int]  # [x1, y1, x2, y2] in 0..1000

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "x": self.x,
            "y": self.y,
            "bbox_norm": self.bbox_norm,
        }


_WINRT_OCR_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ImgPath = $env:AUTOARK_OCR_IMAGE
$Lang = $env:AUTOARK_OCR_LANG
if (-not $Lang) { $Lang = 'zh-Hans-CN' }
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]

$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1)

function Await-WinRt($op, [Type]$t) {
    $m = $asTask.MakeGenericMethod($t)
    $m.Invoke($null, @($op)).GetAwaiter().GetResult()
}

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new($Lang))
if ($null -eq $engine) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
}
if ($null -eq $engine) { throw 'No Windows OCR language pack available.' }

$file = Await-WinRt ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ImgPath)) ([Windows.Storage.StorageFile])
$stream = Await-WinRt ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
try {
    $decoder = Await-WinRt ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await-WinRt ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $w = [double]$bitmap.PixelWidth
    $h = [double]$bitmap.PixelHeight
    $res = Await-WinRt ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    $items = @()
    foreach ($line in $res.Lines) {
        $words = @($line.Words)
        if ($words.Count -eq 0) { continue }
        $minX = ($words | ForEach-Object { $_.BoundingRect.X } | Measure-Object -Minimum).Minimum
        $minY = ($words | ForEach-Object { $_.BoundingRect.Y } | Measure-Object -Minimum).Minimum
        $maxX = ($words | ForEach-Object { $_.BoundingRect.X + $_.BoundingRect.Width } | Measure-Object -Maximum).Maximum
        $maxY = ($words | ForEach-Object { $_.BoundingRect.Y + $_.BoundingRect.Height } | Measure-Object -Maximum).Maximum
        $cx = [int][Math]::Round((($minX + $maxX) / 2.0) * 1000.0 / $w)
        $cy = [int][Math]::Round((($minY + $maxY) / 2.0) * 1000.0 / $h)
        $items += [ordered]@{
            text = ($line.Text -replace '\s+', ' ').Trim()
            x = $cx
            y = $cy
            bbox_norm = @(
                [int][Math]::Round($minX * 1000.0 / $w),
                [int][Math]::Round($minY * 1000.0 / $h),
                [int][Math]::Round($maxX * 1000.0 / $w),
                [int][Math]::Round($maxY * 1000.0 / $h)
            )
        }
    }
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    ConvertTo-Json -InputObject @($items) -Depth 5 -Compress
} finally {
    $stream.Dispose()
}
"""


async def run_windows_ocr(
    image_path: Path,
    language: str = "zh-Hans-CN",
    mock_mode: bool = False,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Run zero-dependency Windows WinRT OCR on a screenshot and return normalized 0..1000 coordinates."""
    if mock_mode:
        mock_items = [
            OCRItem(text="AutoArkKnights MOCK SCREEN", x=220, y=125, bbox_norm=[62, 108, 380, 145]).to_dict(),
            OCRItem(text="START ACTION", x=820, y=833, bbox_norm=[718, 777, 922, 889]).to_dict(),
        ]
        return {"ok": True, "engine": "mock", "items": mock_items}

    if os.name != "nt":
        return {"ok": False, "error": "Windows WinRT OCR is only available on Windows.", "items": []}

    resolved = image_path.resolve()
    if not resolved.is_file():
        return {"ok": False, "error": f"Image file not found: {resolved}", "items": []}

    # Use PowerShell 5.1 (powershell.exe) with UTF-16LE -EncodedCommand + env vars for lossless Unicode paths.
    encoded_cmd = base64.b64encode(_WINRT_OCR_SCRIPT.encode("utf-16le")).decode("ascii")
    env = dict(os.environ)
    env["AUTOARK_OCR_IMAGE"] = str(resolved)
    env["AUTOARK_OCR_LANG"] = language
    proc = await asyncio.create_subprocess_exec(
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-EncodedCommand",
        encoded_cmd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {"ok": False, "error": f"Windows OCR timed out after {timeout}s", "items": []}

    out_text = stdout.decode("utf-8", errors="replace").strip()
    err_text = stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        return {"ok": False, "error": err_text or out_text or f"OCR exit code {proc.returncode}", "items": []}

    if not out_text:
        return {"ok": True, "engine": "windows_winrt", "items": []}

    try:
        parsed = json.loads(out_text)
        if isinstance(parsed, dict):
            parsed = [parsed]
        return {"ok": True, "engine": "windows_winrt", "items": parsed}
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"Failed to parse OCR JSON: {exc}", "raw": out_text[:300], "items": []}
