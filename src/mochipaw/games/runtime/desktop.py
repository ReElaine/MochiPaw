from __future__ import annotations

import io
import os
from pathlib import Path
from typing import Any

DESKTOP_FOREGROUND_LOCK = "desktop:foreground"


def emulator_device_lock(index: int = 0) -> str:
    """Canonical resource lock name for a MuMu / Android emulator instance."""
    return f"device:mumu:{max(0, int(index))}"


def list_visible_windows(title_filter: str = "", *, mock_mode: bool = False) -> list[dict[str, Any]]:
    """List visible top-level Windows desktop windows (for PC native game discovery & capture)."""
    if mock_mode:
        sample = [
            {"hwnd": 1001, "title": "Mock PC Game Client", "rect": [0, 0, 1920, 1080]},
        ]
        q = (title_filter or "").strip().lower()
        return [w for w in sample if not q or q in w["title"].lower()]

    if os.name != "nt":
        return []

    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    results: list[dict[str, Any]] = []
    q = (title_filter or "").strip().lower()

    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        if q and q not in title.lower():
            return True
        rect = wintypes.RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            w = rect.right - rect.left
            h = rect.bottom - rect.top
            if w > 0 and h > 0:
                results.append(
                    {
                        "hwnd": int(hwnd),
                        "title": title,
                        "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
                    }
                )
        return True

    user32.EnumWindows(enum_proc(_cb), 0)
    return results


def capture_desktop_or_window(
    save_path: Path,
    *,
    title_substring: str = "",
    mock_mode: bool = False,
) -> dict[str, Any]:
    """Capture the Windows desktop (or matching top-level window bbox) to PNG for PC native games."""
    from PIL import Image

    save_path.parent.mkdir(parents=True, exist_ok=True)
    if mock_mode:
        img = Image.new("RGB", (1280, 720), color=(24, 28, 40))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        raw = buf.getvalue()
        save_path.write_bytes(raw)
        return {
            "ok": True,
            "width": 1280,
            "height": 720,
            "raw_png_bytes": raw,
            "saved_path": str(save_path.resolve()),
            "window_title": title_substring or "Mock Desktop",
        }

    if os.name != "nt":
        raise RuntimeError("Desktop capture requires Windows (or mock_mode=True).")

    from PIL import ImageGrab

    bbox: tuple[int, int, int, int] | None = None
    matched_title = ""
    if title_substring.strip():
        matches = list_visible_windows(title_substring.strip(), mock_mode=False)
        if not matches:
            raise RuntimeError(f"未找到标题包含 '{title_substring}' 的可见桌面窗口。")
        chosen = matches[0]
        matched_title = str(chosen["title"])
        r = chosen["rect"]
        bbox = (int(r[0]), int(r[1]), int(r[2]), int(r[3]))

    grabbed = ImageGrab.grab(bbox=bbox, all_screens=False)
    buf = io.BytesIO()
    grabbed.save(buf, format="PNG")
    raw = buf.getvalue()
    save_path.write_bytes(raw)
    return {
        "ok": True,
        "width": grabbed.width,
        "height": grabbed.height,
        "raw_png_bytes": raw,
        "saved_path": str(save_path.resolve()),
        "window_title": matched_title or "Desktop",
    }
