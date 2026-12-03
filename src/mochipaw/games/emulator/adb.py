from __future__ import annotations

import asyncio
import io
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from PIL import Image, ImageChops, ImageDraw, ImageStat

logger = logging.getLogger(__name__)

_KEYCODE_MAP: dict[str, str] = {
    "HOME": "3",
    "BACK": "4",
    "ENTER": "66",
    "MENU": "82",
    "ESCAPE": "111",
    "ESC": "111",
}


@dataclass
class CapturedImage:
    width: int
    height: int
    raw_png_bytes: bytes
    vision_jpeg_bytes: bytes
    saved_path: Path | None = None
    has_grid: bool = False


def is_dark_transition_frame(png_bytes: bytes) -> bool:
    """Detect near-black screen transition frames (e.g. battle -> settlement fade-out)."""
    if not png_bytes:
        return True
    try:
        with Image.open(io.BytesIO(png_bytes)) as img:
            gray = img.convert("L")
            stat = ImageStat.Stat(gray)
            mean_luma = stat.mean[0]
            stddev_luma = stat.stddev[0]
            return mean_luma < 8.0 and stddev_luma < 12.0
    except Exception:
        return len(png_bytes) < 10_000


def frame_mean_diff(
    png_a: bytes,
    png_b: bytes,
    sample_size: tuple[int, int] = (320, 180),
) -> float:
    """Compute mean grayscale pixel intensity difference (0..255) between two PNG frames."""
    if not png_a or not png_b:
        return 255.0
    try:
        with Image.open(io.BytesIO(png_a)) as img_a, Image.open(io.BytesIO(png_b)) as img_b:
            gray_a = img_a.convert("L").resize(sample_size, Image.Resampling.BILINEAR)
            gray_b = img_b.convert("L").resize(sample_size, Image.Resampling.BILINEAR)
            diff = ImageChops.difference(gray_a, gray_b)
            return float(ImageStat.Stat(diff).mean[0])
    except Exception:
        return 255.0


def render_vision_image(
    png_bytes: bytes,
    max_width: int = 1280,
    jpeg_quality: int = 75,
    draw_grid: bool = False,
) -> tuple[int, int, bytes]:
    """Decode PNG bytes, optionally overlay a 0..1000 coordinate grid, and compress to JPEG."""
    with Image.open(io.BytesIO(png_bytes)) as img:
        orig_w, orig_h = img.size
        rgb = img.convert("RGB")
        if max_width > 0 and orig_w > max_width:
            scale = max_width / float(orig_w)
            new_h = max(1, int(round(orig_h * scale)))
            rgb = rgb.resize((max_width, new_h), Image.Resampling.LANCZOS)

        if draw_grid:
            rgb = _overlay_normalized_grid(rgb)

        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
        return orig_w, orig_h, buf.getvalue()


def _overlay_normalized_grid(img: Image.Image) -> Image.Image:
    """Draw a subtle 10x10 normalized (0..1000) coordinate grid to assist VLM tapping."""
    base = img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    w, h = base.size

    line_color = (0, 255, 255, 110)
    label_bg = (0, 0, 0, 170)
    label_fg = (255, 255, 0, 235)

    for step in range(100, 1000, 100):
        x = int(round(w * step / 1000.0))
        y = int(round(h * step / 1000.0))
        draw.line([(x, 0), (x, h)], fill=line_color, width=1)
        draw.line([(0, y), (w, y)], fill=line_color, width=1)

        # Top X label
        draw.rectangle([x + 2, 2, x + 30, 15], fill=label_bg)
        draw.text((x + 4, 3), str(step), fill=label_fg)
        # Left Y label
        draw.rectangle([2, y + 2, 30, y + 15], fill=label_bg)
        draw.text((4, y + 3), str(step), fill=label_fg)

    merged = Image.alpha_composite(base, overlay).convert("RGB")
    return merged


def _make_mock_screenshot(width: int = 1280, height: int = 720, label: str = "MOCK SCREEN") -> bytes:
    img = Image.new("RGB", (width, height), (28, 34, 48))
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, width - 40, height - 40], outline=(90, 160, 255), width=3)
    draw.text((80, 80), f"MochiPaw {label}", fill=(240, 240, 255))
    draw.text((80, 120), f"Resolution: {width}x{height}  Time: {time.strftime('%H:%M:%S')}", fill=(180, 210, 255))
    draw.rectangle([920, 560, 1180, 640], fill=(40, 140, 220), outline=(255, 255, 255), width=2)
    draw.text((990, 592), "START ACTION", fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class ADBController:
    """Async ADB wrapper with normalized coordinate helpers and screenshot processing."""

    def __init__(
        self,
        adb_path: str,
        address: str,
        screenshot_dir: Path | str = "data/screenshots",
        mock_mode: bool = False,
    ) -> None:
        self.adb_path = adb_path
        self.address = address
        self.screenshot_dir = Path(screenshot_dir)
        self.mock_mode = mock_mode
        self._cached_resolution: tuple[int, int] = (1280, 720)
        self._resolution_verified: bool = False
        self.mock_actions: list[str] = []

    async def _run(self, args: Sequence[str], timeout: float = 20.0) -> tuple[int, bytes, bytes]:
        cmd = [self.adb_path, *args]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise TimeoutError(f"ADB command timed out after {timeout}s: {' '.join(cmd)}")
        return proc.returncode or 0, stdout, stderr

    async def connect(self) -> tuple[bool, str]:
        if self.mock_mode:
            return True, f"[MOCK] connected to {self.address}"
        rc, out, err = await self._run(["connect", self.address], timeout=15.0)
        text = (out + err).decode("utf-8", errors="replace").strip()
        ok = rc == 0 and ("connected" in text.lower() or "already connected" in text.lower())
        return ok, text

    async def is_connected(self) -> bool:
        if self.mock_mode:
            return True
        rc, out, _ = await self._run(["devices"], timeout=10.0)
        if rc != 0:
            return False
        text = out.decode("utf-8", errors="replace")
        for line in text.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[0] == self.address and parts[1] == "device":
                return True
        return False

    @staticmethod
    def parse_logical_resolution(dumpsys_input: str, wm_size: str = "") -> tuple[int, int] | None:
        """Resolve the active logical display (width, height) respecting landscape/portrait orientation."""
        # 1. Prefer logicalFrame=[0, 0, W, H] or deviceSize=[W, H] from dumpsys input
        m_frame = re.search(r"logicalFrame=\[\d+,\s*\d+,\s*(\d+),\s*(\d+)\]", dumpsys_input)
        if m_frame:
            return int(m_frame.group(1)), int(m_frame.group(2))

        m_vw = re.search(r"Viewport Width:\s*(\d+)", dumpsys_input)
        m_vh = re.search(r"Viewport Height:\s*(\d+)", dumpsys_input)
        if m_vw and m_vh:
            return int(m_vw.group(1)), int(m_vh.group(2))

        # 2. Fallback to wm size adjusted by SurfaceOrientation (1 or 3 => landscape rotation)
        matches = re.findall(r"(\d+)\s*x\s*(\d+)", wm_size)
        if matches:
            w, h = int(matches[-1][0]), int(matches[-1][1])
            m_ori = re.search(r"SurfaceOrientation:\s*(\d+)", dumpsys_input)
            if m_ori and int(m_ori.group(1)) in (1, 3) and h > w:
                w, h = h, w
            return w, h
        return None

    async def get_resolution(self) -> tuple[int, int]:
        if self.mock_mode:
            return self._cached_resolution
        rc_in, out_in, _ = await self._run(["-s", self.address, "shell", "dumpsys", "input"], timeout=10.0)
        dumpsys_text = out_in.decode("utf-8", errors="replace") if rc_in == 0 else ""

        wm_text = ""
        parsed = self.parse_logical_resolution(dumpsys_text, "")
        if parsed is None:
            rc_wm, out_wm, _ = await self._run(["-s", self.address, "shell", "wm", "size"], timeout=10.0)
            wm_text = out_wm.decode("utf-8", errors="replace") if rc_wm == 0 else ""
            parsed = self.parse_logical_resolution(dumpsys_text, wm_text)

        if parsed is not None:
            self._cached_resolution = parsed
            self._resolution_verified = True
        return self._cached_resolution

    def resolve_point(self, x: float, y: float, normalized: bool = True) -> tuple[int, int]:
        w, h = self._cached_resolution
        if normalized:
            px = int(round(max(0.0, min(1000.0, x)) * w / 1000.0))
            py = int(round(max(0.0, min(1000.0, y)) * h / 1000.0))
        else:
            px = int(round(max(0.0, min(float(w - 1), x))))
            py = int(round(max(0.0, min(float(h - 1), y))))
        return px, py

    async def capture_screen(
        self,
        max_width: int = 1280,
        jpeg_quality: int = 75,
        draw_grid: bool = False,
        save: bool = True,
        render_jpeg: bool = True,
    ) -> CapturedImage:
        if self.mock_mode:
            png_bytes = _make_mock_screenshot(*self._cached_resolution)
        else:
            if not await self.is_connected():
                await self.connect()
            rc, out, err = await self._run(["-s", self.address, "exec-out", "screencap", "-p"], timeout=20.0)
            if rc != 0 or not out:
                err_txt = err.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"ADB screencap failed (rc={rc}): {err_txt}")
            png_bytes = out

        if render_jpeg:
            orig_w, orig_h, jpeg_bytes = render_vision_image(
                png_bytes,
                max_width=max_width,
                jpeg_quality=jpeg_quality,
                draw_grid=draw_grid,
            )
        else:
            with Image.open(io.BytesIO(png_bytes)) as img:
                orig_w, orig_h = img.size
            jpeg_bytes = b""
        self._cached_resolution = (orig_w, orig_h)
        self._resolution_verified = True

        saved_path: Path | None = None
        if save:
            self.screenshot_dir.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y%m%d_%H%M%S")
            saved_path = self.screenshot_dir / f"screen_{ts}_{int(time.time() * 1000) % 1000:03d}.png"
            saved_path.write_bytes(png_bytes)

        return CapturedImage(
            width=orig_w,
            height=orig_h,
            raw_png_bytes=png_bytes,
            vision_jpeg_bytes=jpeg_bytes,
            saved_path=saved_path,
            has_grid=draw_grid if render_jpeg else False,
        )

    async def capture_settled_screen(
        self,
        max_width: int = 1280,
        jpeg_quality: int = 75,
        draw_grid: bool = False,
        save: bool = True,
        max_attempts: int = 8,
        interval_s: float = 0.7,
        render_jpeg: bool = True,
        require_stable: bool = False,
        stable_threshold: float = 1.8,
    ) -> CapturedImage:
        """Capture screen, skipping dark fade-out frames and optionally waiting for inter-frame stability."""
        attempts = 1 if (self.mock_mode and not require_stable) else max(1, int(max_attempts))
        last_cap: CapturedImage | None = None
        prev_non_dark_png: bytes | None = None
        for idx in range(attempts):
            cap = await self.capture_screen(
                max_width=max_width,
                jpeg_quality=jpeg_quality,
                draw_grid=draw_grid,
                save=False,
                render_jpeg=False,
            )
            last_cap = cap
            is_last = idx == attempts - 1
            if is_dark_transition_frame(cap.raw_png_bytes) and not is_last:
                prev_non_dark_png = None
                logger.debug(
                    "Skipped dark transition frame (attempt %d/%d, png=%d bytes)",
                    idx + 1,
                    attempts,
                    len(cap.raw_png_bytes),
                )
                await asyncio.sleep(interval_s)
                continue

            if require_stable and not is_last:
                if prev_non_dark_png is None:
                    prev_non_dark_png = cap.raw_png_bytes
                    await asyncio.sleep(interval_s)
                    continue
                diff = frame_mean_diff(prev_non_dark_png, cap.raw_png_bytes)
                if diff > stable_threshold:
                    logger.debug(
                        "Screen still animating (attempt %d/%d, mean_diff=%.2f > %.2f); waiting...",
                        idx + 1,
                        attempts,
                        diff,
                        stable_threshold,
                    )
                    prev_non_dark_png = cap.raw_png_bytes
                    await asyncio.sleep(interval_s)
                    continue

            if render_jpeg:
                _, _, cap.vision_jpeg_bytes = render_vision_image(
                    cap.raw_png_bytes,
                    max_width=max_width,
                    jpeg_quality=jpeg_quality,
                    draw_grid=draw_grid,
                )
                cap.has_grid = draw_grid
            if save:
                self.screenshot_dir.mkdir(parents=True, exist_ok=True)
                ts = time.strftime("%Y%m%d_%H%M%S")
                saved_path = self.screenshot_dir / f"screen_{ts}_{int(time.time() * 1000) % 1000:03d}.png"
                saved_path.write_bytes(cap.raw_png_bytes)
                cap.saved_path = saved_path
            return cap
        assert last_cap is not None
        return last_cap

    async def tap(self, x: float, y: float, normalized: bool = True) -> tuple[int, int]:
        if not self._resolution_verified and not self.mock_mode:
            await self.get_resolution()
        px, py = self.resolve_point(x, y, normalized=normalized)
        if self.mock_mode:
            self.mock_actions.append(f"tap({px},{py})")
            return px, py
        rc, _, err = await self._run(["-s", self.address, "shell", "input", "tap", str(px), str(py)], timeout=10.0)
        if rc != 0:
            raise RuntimeError(f"ADB tap failed: {err.decode('utf-8', errors='replace').strip()}")
        return px, py

    async def swipe(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        duration_ms: int = 350,
        normalized: bool = True,
    ) -> tuple[tuple[int, int], tuple[int, int]]:
        if not self._resolution_verified and not self.mock_mode:
            await self.get_resolution()
        p1 = self.resolve_point(x1, y1, normalized=normalized)
        p2 = self.resolve_point(x2, y2, normalized=normalized)
        dur = max(50, min(5000, int(duration_ms)))
        if self.mock_mode:
            self.mock_actions.append(f"swipe({p1[0]},{p1[1]}->{p2[0]},{p2[1]},{dur}ms)")
            return p1, p2
        rc, _, err = await self._run(
            [
                "-s",
                self.address,
                "shell",
                "input",
                "swipe",
                str(p1[0]),
                str(p1[1]),
                str(p2[0]),
                str(p2[1]),
                str(dur),
            ],
            timeout=15.0,
        )
        if rc != 0:
            raise RuntimeError(f"ADB swipe failed: {err.decode('utf-8', errors='replace').strip()}")
        return p1, p2

    async def keyevent(self, key: str | int) -> str:
        code = _KEYCODE_MAP.get(str(key).upper(), str(key))
        if self.mock_mode:
            self.mock_actions.append(f"keyevent({code})")
            return code
        rc, _, err = await self._run(["-s", self.address, "shell", "input", "keyevent", code], timeout=10.0)
        if rc != 0:
            raise RuntimeError(f"ADB keyevent failed: {err.decode('utf-8', errors='replace').strip()}")
        return code

    async def current_foreground_app(self) -> str:
        if self.mock_mode:
            return "com.hypergryph.arknights.bilibili/com.u8.sdk.U8UnityContext"
        rc, out, _ = await self._run(
            ["-s", self.address, "shell", "dumpsys", "window", "windows"],
            timeout=10.0,
        )
        if rc != 0:
            return "unknown"
        text = out.decode("utf-8", errors="replace")
        for pattern in (r"mCurrentFocus=Window\{[^\}]+\s+([^\s\}]+)\}", r"mFocusedApp=.*?([a-zA-Z0-9_.]+/[a-zA-Z0-9_.$]+)"):
            match = re.search(pattern, text)
            if match:
                return match.group(1)
        return "unknown"
