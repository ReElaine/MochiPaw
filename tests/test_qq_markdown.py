from __future__ import annotations

import asyncio
import io
import json
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from PIL import Image

from autoarkknights.bot.qq_markdown import (
    has_rich_markdown,
    markdown_to_clean_text,
    render_markdown_card_png,
    sanitize_for_qq_markdown,
)
from autoarkknights.bot.qq_official import QQOfficialBotClient
from autoarkknights.config import QQOfficialConfig


class _MockQQMdServer:
    def __init__(self, reject_native_markdown: bool = False) -> None:
        self.reject_native_markdown = reject_native_markdown
        self.sent_messages: list[dict] = []
        self.uploaded_files: list[dict] = []
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: Thread | None = None
        self.port: int = 0

    def start(self) -> None:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                if self.path == "/app/getAppAccessToken":
                    self._json(200, {"access_token": "tok_md_test", "expires_in": 7200})
                    return
                if self.path.endswith("/files"):
                    parent.uploaded_files.append(body)
                    self._json(200, {"file_info": f"file_md_{len(parent.uploaded_files)}"})
                    return
                if self.path.endswith("/messages"):
                    if body.get("msg_type") == 2 and parent.reject_native_markdown:
                        self._json(403, {"code": 11253, "message": "ErrorCheckAppPrivilegeNotPass: no markdown permission"})
                        return
                    parent.sent_messages.append(body)
                    self._json(200, {"id": f"sent_{len(parent.sent_messages)}"})
                    return
                self._json(404, {"error": "not found"})

            def _json(self, status: int, data: dict) -> None:
                raw = json.dumps(data).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()


class QQMarkdownTests(unittest.IsolatedAsyncioTestCase):
    def test_sanitize_and_clean_text_and_rich_detection(self) -> None:
        sample = (
            "## 关卡分析\n"
            "查看 [config.py](file:///c:/WorkSpace/config.py) 和 [PRTS](https://prts.maa.plus/demo)。\n\n"
            "| 关卡 | 推荐模型 | 耗时 |\n"
            "| --- | --- | --- |\n"
            "| DS-1 | Hydrogen Low | 3.5s |\n"
            "| DS-2 | Neon Low | 6.5s |\n\n"
            "```python\nprint('hello')\n```\n"
        )
        self.assertTrue(has_rich_markdown(sample))
        self.assertFalse(has_rich_markdown("好的喵，已经开始打 **DS-1** 啦~"))

        native_md = sanitize_for_qq_markdown(sample)
        self.assertIn("## 关卡分析", native_md)
        self.assertIn("`config.py`", native_md)
        self.assertNotIn("file:///", native_md)
        self.assertNotIn("https://", native_md)
        self.assertNotIn("| --- |", native_md)
        self.assertIn("- **DS-1**｜推荐模型: Hydrogen Low · 耗时: 3.5s", native_md)

        clean_txt = markdown_to_clean_text(sample)
        self.assertIn("【关卡分析】", clean_txt)
        self.assertNotIn("**", clean_txt)
        self.assertNotIn("##", clean_txt)
        self.assertIn("• DS-1｜推荐模型: Hydrogen Low · 耗时: 3.5s", clean_txt)

    def test_render_markdown_card_png_valid_image(self) -> None:
        md = (
            "# 今日战报\n"
            "已经完成 **DS-1** 和 `DS-2` 自动抄作业啦喵！\n\n"
            "> 提示：理智还剩 85 点。\n\n"
            "| 关卡 | 结果 | 耗时 |\n"
            "| --- | --- | --- |\n"
            "| DS-1 | 三星通关 | 1m42s |\n"
            "| DS-2 | 三星通关 | 2m05s |\n\n"
            "- 已自动保存结算截图\n"
            "- 已同步最新作业\n\n"
            "```yaml\nstage: DS-1\n```\n"
        )
        png_bytes = render_markdown_card_png(md)
        self.assertGreater(len(png_bytes), 1000)
        with Image.open(io.BytesIO(png_bytes)) as img:
            self.assertEqual(img.format, "PNG")
            self.assertEqual(img.width, 860)
            self.assertGreater(img.height, 250)

    async def test_send_c2c_markdown_native_and_permission_fallback(self) -> None:
        # 1. Native Markdown allowed -> msg_type=2
        srv_ok = _MockQQMdServer(reject_native_markdown=False)
        srv_ok.start()
        try:
            cfg = QQOfficialConfig(
                app_id="1001",
                client_secret="sec",
                markdown_mode="auto",
                api_base_url=f"http://127.0.0.1:{srv_ok.port}",
                token_url=f"http://127.0.0.1:{srv_ok.port}/app/getAppAccessToken",
            )
            client = QQOfficialBotClient(cfg, on_message=lambda _m: asyncio.sleep(0))
            try:
                used = await client.send_c2c_markdown("UID_1", "## 标题\n- 项目 1")
                self.assertEqual(used, "native")
                self.assertTrue(client.native_markdown_supported)
                self.assertEqual(srv_ok.sent_messages[0]["msg_type"], 2)
                self.assertIn("## 标题", srv_ok.sent_messages[0]["markdown"]["content"])
            finally:
                await client.close()
        finally:
            srv_ok.stop()

        # 2. Native Markdown denied (11253) -> rich Markdown becomes PNG card (msg_type=7), short chat becomes clean text (msg_type=0)
        srv_deny = _MockQQMdServer(reject_native_markdown=True)
        srv_deny.start()
        try:
            cfg = QQOfficialConfig(
                app_id="1001",
                client_secret="sec",
                markdown_mode="auto",
                api_base_url=f"http://127.0.0.1:{srv_deny.port}",
                token_url=f"http://127.0.0.1:{srv_deny.port}/app/getAppAccessToken",
            )
            client = QQOfficialBotClient(cfg, on_message=lambda _m: asyncio.sleep(0))
            try:
                used_rich = await client.send_c2c_markdown("UID_1", "## 战报\n| 关卡 | 结果 |\n| --- | --- |\n| DS-1 | 三星 |")
                self.assertEqual(used_rich, "image")
                self.assertFalse(client.native_markdown_supported)
                self.assertEqual(len(srv_deny.uploaded_files), 1)
                self.assertEqual(srv_deny.sent_messages[-1]["msg_type"], 7)

                # Short casual reply uses clean text (no raw **) without re-probing native msg_type=2
                used_short = await client.send_c2c_markdown("UID_1", "好的喵，马上帮你打 **DS-1**！")
                self.assertEqual(used_short, "text")
                self.assertEqual(srv_deny.sent_messages[-1]["msg_type"], 0)
                self.assertEqual(srv_deny.sent_messages[-1]["content"], "好的喵，马上帮你打 DS-1！")
            finally:
                await client.close()
        finally:
            srv_deny.stop()


if __name__ == "__main__":
    unittest.main()
