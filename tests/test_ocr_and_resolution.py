from __future__ import annotations

import io
import unittest

from PIL import Image

from autoarkknights.games.emulator.adb import ADBController, is_dark_transition_frame
from autoarkknights.games.emulator.ocr import cluster_line_words, find_ocr_matches, normalize_ocr_text


class OCRAndResolutionTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
