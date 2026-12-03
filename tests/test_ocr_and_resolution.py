from __future__ import annotations

import asyncio
import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from mochipaw.games.emulator.adb import ADBController, CapturedImage, frame_mean_diff, is_dark_transition_frame
from mochipaw.games.emulator.ocr import cluster_line_words, find_ocr_matches, normalize_ocr_text


class OCRAndResolutionTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_logical_resolution_landscape_vs_portrait_wm_size(self) -> None:
        dumpsys = """
      Viewport Width: 1280
      Viewport Height: 720
      Viewport INTERNAL: displayId=0, orientation=1, logicalFrame=[0, 0, 1280, 720], physicalFrame=[0, 0, 1280, 720]
      SurfaceOrientation: 1
"""
        self.assertEqual(
            ADBController.parse_logical_resolution(dumpsys, "Physical size: 720x1280"),
            (1280, 720),
        )
        # Fallback with only SurfaceOrientation=1 and portrait wm size
        self.assertEqual(
            ADBController.parse_logical_resolution("SurfaceOrientation: 1", "Physical size: 720x1280"),
            (1280, 720),
        )
        # Portrait orientation=0 stays portrait
        self.assertEqual(
            ADBController.parse_logical_resolution("SurfaceOrientation: 0", "Physical size: 720x1280"),
            (720, 1280),
        )

    def test_normalize_ocr_text_strips_cjk_gaps(self) -> None:
        self.assertEqual(normalize_ocr_text("剩 余 可 放 置 角 色 ： 8"), "剩余可放置角色：8")
        self.assertEqual(normalize_ocr_text("开 始 行 动"), "开始行动")
        self.assertEqual(normalize_ocr_text("START ACTION"), "START ACTION")

    def test_cluster_line_words_splits_distant_buttons(self) -> None:
        # Two buttons on the same horizontal row: "干员" on the left and "开始行动" on the right
        words = [
            {"t": "干", "x": 100, "y": 600, "w": 24, "h": 24},
            {"t": "员", "x": 126, "y": 600, "w": 24, "h": 24},
            {"t": "开", "x": 1000, "y": 600, "w": 24, "h": 24},
            {"t": "始", "x": 1026, "y": 600, "w": 24, "h": 24},
            {"t": "行", "x": 1052, "y": 600, "w": 24, "h": 24},
            {"t": "动", "x": 1078, "y": 600, "w": 24, "h": 24},
        ]
        clusters = cluster_line_words(words, img_w=1280, img_h=720)
        self.assertEqual(len(clusters), 2)
        self.assertEqual(clusters[0]["text"], "干员")
        self.assertEqual(clusters[1]["text"], "开始行动")
        self.assertLess(clusters[0]["x"], 150)
        self.assertGreater(clusters[1]["x"], 800)

        hits = find_ocr_matches(clusters, "开始行动")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["text"], "开始行动")

        # Dash/dot OCR confusion fallback (e.g. OS-10 recognized as OS．10)
        stage_items = [{"text": "OS．10", "x": 500, "y": 623, "bbox_norm": [470, 608, 529, 638]}]
        stage_hits = find_ocr_matches(stage_items, "OS-10")
        self.assertEqual(len(stage_hits), 1)
        self.assertEqual(stage_hits[0]["x"], 500)

    def test_dark_transition_frame_detection(self) -> None:
        buf_black = io.BytesIO()
        Image.new("RGB", (1280, 720), (0, 0, 0)).save(buf_black, format="PNG")
        self.assertTrue(is_dark_transition_frame(buf_black.getvalue()))

        buf_normal = io.BytesIO()
        img = Image.new("RGB", (1280, 720), (24, 30, 42))
        img.putpixel((100, 100), (255, 255, 255))
        img.save(buf_normal, format="PNG")
        self.assertFalse(is_dark_transition_frame(buf_normal.getvalue()))

    async def test_frame_mean_diff_and_capture_settled_screen_waits_for_stability(self) -> None:
        def _make_png(rects: list[tuple[int, int, int, int]], bg: tuple[int, int, int] = (30, 36, 48)) -> bytes:
            im = Image.new("RGB", (640, 360), bg)
            dr = ImageDraw.Draw(im)
            for r in rects:
                dr.rectangle(r, fill=(240, 220, 90))
            b = io.BytesIO()
            im.save(b, format="PNG")
            return b.getvalue()

        f_dark = _make_png([], bg=(0, 0, 0))
        f_anim1 = _make_png([(40, 40, 160, 140)])
        f_anim2 = _make_png([(40, 40, 160, 140), (200, 40, 340, 140), (40, 220, 560, 330)])
        f_settled = _make_png([(40, 40, 160, 140), (200, 40, 340, 140), (40, 220, 560, 330)])

        self.assertGreater(frame_mean_diff(f_anim1, f_anim2), 5.0)
        self.assertEqual(frame_mean_diff(f_anim2, f_settled), 0.0)

        frames = [f_dark, f_anim1, f_anim2, f_settled]
        calls = {"n": 0}

        with tempfile.TemporaryDirectory() as td:
            adb = ADBController("adb", "127.0.0.1:16384", screenshot_dir=Path(td), mock_mode=True)

            async def _fake_capture_screen(**_kw: object) -> CapturedImage:
                idx = min(calls["n"], len(frames) - 1)
                calls["n"] += 1
                raw = frames[idx]
                return CapturedImage(width=640, height=360, raw_png_bytes=raw, vision_jpeg_bytes=b"")

            adb.capture_screen = _fake_capture_screen  # type: ignore[method-assign]
            cap = await adb.capture_settled_screen(
                save=True,
                max_attempts=8,
                interval_s=0.01,
                render_jpeg=True,
                require_stable=True,
                stable_threshold=1.8,
            )
            # Must skip dark frame, wait past anim1 -> anim2 diff, and return on settled 4th frame
            self.assertEqual(calls["n"], 4)
            self.assertEqual(cap.raw_png_bytes, f_settled)
            self.assertIsNotNone(cap.saved_path)
            assert cap.saved_path is not None
            self.assertTrue(cap.saved_path.is_file())
            self.assertGreater(len(cap.vision_jpeg_bytes), 50)


if __name__ == "__main__":
    unittest.main()
