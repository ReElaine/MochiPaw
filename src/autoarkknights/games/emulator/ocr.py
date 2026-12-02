from __future__ import annotations

import asyncio
import base64
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Strip spaces inserted by WinRT OCR between CJK characters and common CJK punctuation
_CJK_SPACE_RE = re.compile(
    r"(?<=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])\s+(?=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef0-9A-Za-z:/\-+])"
    r"|(?<=[0-9A-Za-z:/\-+])\s+(?=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])"
)


def normalize_ocr_text(text: str) -> str:
    """Clean WinRT OCR spacing artifacts while preserving normal English word spaces."""
    s = re.sub(r"\s+", " ", text).strip()
    return _CJK_SPACE_RE.sub("", s)


def cluster_line_words(
    words: list[dict[str, Any]],
    img_w: float,
    img_h: float,
    gap_factor: float = 1.6,
) -> list[dict[str, Any]]:
    """Split a single WinRT OCR line into separate clickable button clusters when words are far apart."""
    if not words or img_w <= 0 or img_h <= 0:
        return []

    ordered = sorted(words, key=lambda w: float(w["x"]))
    clusters: list[list[dict[str, Any]]] = [[ordered[0]]]

    for w in ordered[1:]:
        prev = clusters[-1][-1]
        prev_right = float(prev["x"]) + float(prev["w"])
        gap = float(w["x"]) - prev_right
        ref_h = max(float(prev["h"]), float(w["h"]), 8.0)
        if gap > ref_h * gap_factor:
            clusters.append([w])
        else:
            clusters[-1].append(w)

    results: list[dict[str, Any]] = []
    for group in clusters:
        min_x = min(float(it["x"]) for it in group)
        min_y = min(float(it["y"]) for it in group)
        max_x = max(float(it["x"]) + float(it["w"]) for it in group)
        max_y = max(float(it["y"]) + float(it["h"]) for it in group)
        raw_text = " ".join(str(it["t"]) for it in group)
        text = normalize_ocr_text(raw_text)
        if not text:
            continue
        cx = int(round(((min_x + max_x) / 2.0) * 1000.0 / img_w))
        cy = int(round(((min_y + max_y) / 2.0) * 1000.0 / img_h))
        results.append(
            {
                "text": text,
                "x": cx,
                "y": cy,
                "bbox_norm": [
                    int(round(min_x * 1000.0 / img_w)),
                    int(round(min_y * 1000.0 / img_h)),
                    int(round(max_x * 1000.0 / img_w)),
                    int(round(max_y * 1000.0 / img_h)),
                ],
            }
        )
    return results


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
    $w = [int]$bitmap.PixelWidth
    $h = [int]$bitmap.PixelHeight
    $res = Await-WinRt ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    $linesOut = @()
    foreach ($line in $res.Lines) {
        $words = @()
        foreach ($wd in $line.Words) {
            $r = $wd.BoundingRect
            $words += [ordered]@{
                t = [string]$wd.Text
                x = [double]$r.X
                y = [double]$r.Y
                w = [double]$r.Width
                h = [double]$r.Height
            }
        }
        if ($words.Count -gt 0) {
            $linesOut += ,$words
        }
    }
    $payload = [ordered]@{ width = $w; height = $h; lines = $linesOut }
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    ConvertTo-Json -InputObject $payload -Depth 6 -Compress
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
    """Run zero-dependency Windows WinRT OCR with button-level horizontal clustering."""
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
        img_w = float(parsed.get("width") or 0)
        img_h = float(parsed.get("height") or 0)
        raw_lines = parsed.get("lines") or []
        items: list[dict[str, Any]] = []
        for line_words in raw_lines:
            if isinstance(line_words, dict):
                line_words = [line_words]
            if isinstance(line_words, list):
                items.extend(cluster_line_words(line_words, img_w, img_h))
        return {"ok": True, "engine": "windows_winrt", "width": int(img_w), "height": int(img_h), "items": items}
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"Failed to parse OCR JSON: {exc}", "raw": out_text[:300], "items": []}


def compact_ocr_payload(ocr_data: dict[str, Any], include_bbox: bool = False) -> dict[str, Any]:
    """Strip verbose OCR fields to keep MCP tool responses compact for LLM context."""
    if not ocr_data.get("ok"):
        return {
            "ok": False,
            "error": str(ocr_data.get("error") or "OCR failed"),
            "items": [],
        }
    compact_items: list[dict[str, Any]] = []
    for it in ocr_data.get("items") or []:
        if not isinstance(it, dict):
            continue
        entry: dict[str, Any] = {
            "text": it.get("text", ""),
            "x": it.get("x", 0),
            "y": it.get("y", 0),
        }
        if include_bbox and "bbox_norm" in it:
            entry["bbox_norm"] = it["bbox_norm"]
        compact_items.append(entry)
    return {"ok": True, "items": compact_items}


_PUNCT_NORM_RE = re.compile(r"[\s\-－—–·•\.．_]+")


def find_ocr_matches(items: list[dict[str, Any]], query: str, exact: bool = False) -> list[dict[str, Any]]:
    """Find OCR items matching a target button text (ignoring spaces, case, and dash/dot OCR confusions)."""
    needle = re.sub(r"\s+", "", query).lower()
    if not needle:
        return []
    matches: list[dict[str, Any]] = []
    for item in items:
        cand = re.sub(r"\s+", "", str(item.get("text") or "")).lower()
        if not cand:
            continue
        if exact:
            if cand == needle:
                matches.append(item)
        else:
            if needle in cand or cand == needle:
                matches.append(item)
    if matches:
        return matches

    # Fallback: normalize dash/dot confusions common in game fonts (e.g. 'OS-10' recognized as 'OS．10')
    fuzzy_needle = _PUNCT_NORM_RE.sub("-", query.strip()).lower()
    if not fuzzy_needle:
        return []
    for item in items:
        fuzzy_cand = _PUNCT_NORM_RE.sub("-", str(item.get("text") or "").strip()).lower()
        if not fuzzy_cand:
            continue
        if exact:
            if fuzzy_cand == fuzzy_needle:
                matches.append(item)
        else:
            if fuzzy_needle in fuzzy_cand:
                matches.append(item)
    return matches
