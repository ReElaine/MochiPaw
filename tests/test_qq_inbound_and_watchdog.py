from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from mochipaw.bot.qq_official import (
    OP_DISPATCH,
    OP_HEARTBEAT,
    OP_HELLO,
    OP_IDENTIFY,
    OfficialQQMessage,
    QQOfficialBotClient,
    classify_inbound_attachment,
    extract_content_disposition_filename,
    sanitize_inbound_filename,
)
from mochipaw.bridge.plugin_installer import install_agy_plugin
from mochipaw.bridge.service import AgyQQBridgeService
from mochipaw.config import AgyBridgeConfig, AppConfig, ArknightsConfig, QQOfficialConfig, RuntimeConfig
from tests.qq_bridge_fixtures import MOCK_ACP_BASIC_SCRIPT, _MockQQPlatform


class QQInboundAndWatchdogTests(unittest.IsolatedAsyncioTestCase):
    async def test_inbound_filename_sanitization_and_classification(self) -> None:
        self.assertEqual(sanitize_inbound_filename("../../etc/基建换班.json"), ("基建换班", ".json"))
        self.assertEqual(sanitize_inbound_filename(r"..\..\Windows\win.ini"), ("win", ".ini"))
        self.assertEqual(sanitize_inbound_filename(r"C:\Users\alice\plan<1>:?.YAML"), ("plan_1", ".yaml"))
        self.assertEqual(sanitize_inbound_filename("CON.txt"), ("_CON", ".txt"))
        self.assertEqual(sanitize_inbound_filename("../../.."), ("", ""))
        self.assertEqual(sanitize_inbound_filename(".env"), ("env", ""))

        self.assertEqual(
            extract_content_disposition_filename("attachment; filename*=UTF-8''%E6%8D%A2%E7%8F%AD.json"),
            "换班.json",
        )
        self.assertEqual(
            extract_content_disposition_filename('attachment; filename="maa_plan.yaml"'),
            "maa_plan.yaml",
        )

        self.assertEqual(classify_inbound_attachment(".json", "file"), ("file", ".json"))
        self.assertEqual(classify_inbound_attachment(".json", "application/octet-stream"), ("file", ".json"))
        self.assertEqual(classify_inbound_attachment(".yaml", ""), ("file", ".yaml"))
        self.assertEqual(classify_inbound_attachment(".log", "text/plain; charset=utf-8"), ("file", ".log"))
        self.assertEqual(classify_inbound_attachment(".zip", "application/zip"), ("file", ".zip"))
        self.assertEqual(classify_inbound_attachment(".png", "image/png"), ("image", ".png"))
        self.assertEqual(classify_inbound_attachment("", "application/json; charset=utf-8"), ("file", ".json"))
        self.assertEqual(classify_inbound_attachment("", "image/webp"), ("image", ".webp"))
        self.assertEqual(classify_inbound_attachment(".exe", "image/png"), (None, ".exe"))
        self.assertEqual(classify_inbound_attachment(".exe", "text/plain"), (None, ".exe"))
        self.assertEqual(classify_inbound_attachment("", "video/mp4"), (None, ""))

    async def test_qq_c2c_inbound_non_image_and_mixed_attachments_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mock_script = root / "mock_acp_basic.py"
            mock_script.write_text(MOCK_ACP_BASIC_SCRIPT, encoding="utf-8")

            inbound_dir = root / "custom_inbound"
            data_dir = root / "data"
            fake_home = root / "home"

            platform = _MockQQPlatform()
            await platform.start()
            base_url = f"http://127.0.0.1:{platform.http_port}"
            shift_json_bytes = json.dumps(
                {"title": "基建三班倒", "plans": [{"name": "早班", "rooms": {}}]},
                ensure_ascii=False,
            ).encode("utf-8")
            fake_png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
            yaml_bytes = b"mode: auto\ninterval: 60\n"
            oversize_bytes = b"x" * 4096

            platform.download_files["/downloads/shift"] = (shift_json_bytes, "application/octet-stream", {})
            platform.download_files["/downloads/shot"] = (fake_png_bytes, "image/png", {})
            platform.download_files["/downloads/cd_yaml"] = (
                yaml_bytes,
                "application/octet-stream",
                {"Content-Disposition": "attachment; filename*=UTF-8''%E9%85%8D%E7%BD%AE.yaml"},
            )
            platform.download_files["/downloads/big_stream"] = (oversize_bytes, "text/plain", {})
            platform.download_files["/downloads/evil_exe"] = (b"MZfake", "application/x-msdownload", {})

            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=False, mock_mode=True),
                    runtime=RuntimeConfig(
                        data_dir=str(data_dir),
                        screenshot_dir=str(data_dir / "screenshots"),
                    ),
                    qq_official=QQOfficialConfig(
                        app_id="app_att",
                        client_secret="sec_att",
                        allowed_openids=["OPENID_ATT"],
                        inbound_media_dir=str(inbound_dir),
                        inbound_max_file_bytes=2048,
                        streaming_enabled=False,
                        api_base_url=base_url,
                        token_url=f"{base_url}/app/getAppAccessToken",
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="acp",
                        workdir=str(root),
                        proxy_url="none",
                        mcp_port=0,
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=False,
                        progress_hint_seconds=0,
                        sessions_file=str(data_dir / "agy_sessions.json"),
                    ),
                )

                inst = install_agy_plugin(cfg, config_path=root / "config.yaml", mode="http", home_dir=fake_home)
                added_perms = inst["added_permissions"]
                self.assertTrue(
                    any(p.startswith("read_file(") and "custom_inbound" in p for p in added_perms),
                    f"Expected read_file permission for custom inbound dir, got: {added_perms}",
                )

                svc = AgyQQBridgeService(cfg, agy_command_override=[sys.executable, str(mock_script)])
                await svc.start()
                await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)

                    await platform.push_c2c_event(
                        "msg_mix_1",
                        "OPENID_ATT",
                        "帮我看看这个基建换班表",
                        seq=2,
                        attachments=[
                            {
                                "url": f"{base_url}/downloads/shift",
                                "filename": "../../基建换班.json",
                                "content_type": "file",
                                "size": len(shift_json_bytes),
                            },
                            {
                                "url": f"{base_url}/downloads/shot",
                                "filename": "ui_shot.png",
                                "content_type": "image/png",
                                "size": len(fake_png_bytes),
                            },
                        ],
                    )
                    for _ in range(80):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)

                    def _sent_text(idx: int) -> str:
                        pl = platform.sent_messages[idx]["payload"]
                        return str(pl.get("content") or (pl.get("markdown") or {}).get("content") or "")

                    self.assertEqual(len(platform.sent_messages), 1)
                    reply1 = _sent_text(0)
                    self.assertIn("帮我看看这个基建换班表", reply1)
                    self.assertIn("[用户附带普通文件:", reply1)
                    self.assertIn("文件名: 基建换班.json", reply1)
                    self.assertIn("类型: .json", reply1)
                    self.assertIn("请用 read_file 读取文件内容", reply1)
                    self.assertIn("[用户附带图片文件:", reply1)
                    self.assertIn("文件名: ui_shot.png", reply1)

                    saved_jsons = list(inbound_dir.glob("*_基建换班.json"))
                    self.assertEqual(len(saved_jsons), 1)
                    self.assertEqual(saved_jsons[0].read_bytes(), shift_json_bytes)
                    self.assertFalse((root / "基建换班.json").exists())

                    await platform.push_c2c_event(
                        "msg_bare_yaml",
                        "OPENID_ATT",
                        "",
                        seq=3,
                        attachments=[{"url": f"{base_url}/downloads/cd_yaml", "content_type": "file"}],
                    )
                    for _ in range(80):
                        if len(platform.sent_messages) >= 2:
                            break
                        await asyncio.sleep(0.05)

                    self.assertEqual(len(platform.sent_messages), 2)
                    reply2 = _sent_text(1)
                    self.assertIn("[用户附带普通文件:", reply2)
                    self.assertIn("文件名: 配置.yaml", reply2)
                    self.assertIn("类型: .yaml", reply2)
                    saved_yamls = list(inbound_dir.glob("*_配置.yaml"))
                    self.assertEqual(len(saved_yamls), 1)
                    self.assertEqual(saved_yamls[0].read_bytes(), yaml_bytes)

                    files_before = set(inbound_dir.iterdir())
                    await platform.push_c2c_event(
                        "msg_rejected_only",
                        "OPENID_ATT",
                        "",
                        seq=4,
                        attachments=[
                            {
                                "url": f"{base_url}/downloads/evil_exe",
                                "filename": "dropper.exe",
                                "content_type": "application/octet-stream",
                                "size": 6,
                            },
                            {
                                "url": f"{base_url}/downloads/big_stream",
                                "filename": "huge_meta.json",
                                "content_type": "application/json",
                                "size": 99999,
                            },
                            {
                                "url": f"{base_url}/downloads/big_stream",
                                "filename": "huge_stream.txt",
                                "content_type": "text/plain",
                            },
                        ],
                    )
                    for _ in range(80):
                        if len(platform.sent_messages) >= 3:
                            break
                        await asyncio.sleep(0.05)

                    self.assertEqual(len(platform.sent_messages), 3)
                    reply3 = _sent_text(2)
                    self.assertIn("未能接收", reply3)
                    self.assertIn("dropper.exe", reply3)
                    self.assertIn("不支持的文件类型", reply3)
                    self.assertIn("huge_meta.json", reply3)
                    self.assertIn("huge_stream.txt", reply3)
                    self.assertIn("超过上限", reply3)
                    self.assertNotIn("/downloads/evil_exe", platform.download_requests)
                    self.assertEqual(set(inbound_dir.iterdir()), files_before)
                finally:
                    await svc.stop()
            finally:
                await platform.stop()

    async def test_qq_ws_heartbeat_watchdog_reconnects_on_missed_ack(self) -> None:
        conn_count = 0
        second_ready = asyncio.Event()

        class _WatchdogMockPlatform(_MockQQPlatform):
            async def _handle_ws(self, ws: Any) -> None:
                nonlocal conn_count
                conn_count += 1
                cid = conn_count
                self._ws_client = ws
                await ws.send(json.dumps({"op": OP_HELLO, "d": {"heartbeat_interval": 80}}))
                try:
                    async for raw in ws:
                        frame = json.loads(raw)
                        op = frame.get("op")
                        if op == OP_IDENTIFY:
                            self.identified_payloads.append(frame["d"])
                            await ws.send(
                                json.dumps(
                                    {
                                        "op": OP_DISPATCH,
                                        "s": 1,
                                        "t": "READY",
                                        "d": {"session_id": f"sess-{cid}", "user": {"username": "WatchdogBot"}},
                                    }
                                )
                            )
                            if cid >= 2:
                                second_ready.set()
                        elif op == 6:
                            await ws.send(json.dumps({"op": OP_DISPATCH, "s": 2, "t": "RESUMED", "d": {}}))
                            if cid >= 2:
                                second_ready.set()
                        elif op == OP_HEARTBEAT and cid >= 2:
                            await ws.send(json.dumps({"op": 11}))
                except Exception:
                    pass

        platform = _WatchdogMockPlatform()
        await platform.start()
        try:
            cfg = QQOfficialConfig(
                app_id="1020001",
                client_secret="sec_wd",
                api_base_url=f"http://127.0.0.1:{platform.http_port}",
                token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
            )

            async def _noop(_msg: OfficialQQMessage) -> None:
                return None

            client = QQOfficialBotClient(config=cfg, on_message=_noop)
            client._min_heartbeat_interval_s = 0.08
            client.start_background()
            try:
                await asyncio.wait_for(second_ready.wait(), timeout=5.0)
                self.assertGreaterEqual(conn_count, 2)
            finally:
                await client.close()
        finally:
            await platform.stop()


if __name__ == "__main__":
    unittest.main()
