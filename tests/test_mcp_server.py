from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx

from autoarkknights.config import AppConfig
from autoarkknights.core.registry import ToolRegistry
from autoarkknights.core.task_manager import TaskManager
from autoarkknights.games.arknights.plugin import ArknightsPlugin
from autoarkknights.mcp.server import MCPProtocolHandler, StreamableHTTPMCPServer


class MCPServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_stdio_subprocess_end_to_end(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_file = root / "config.yaml"
            cfg_file.write_text(
                f"""
arknights:
  enabled: true
  maa_dir: "{str(root / 'maa').replace(chr(92), chr(92) * 2)}"
  copilot_cache_dir: "{str(root / 'copilots').replace(chr(92), chr(92) * 2)}"
  mock_mode: true
runtime:
  data_dir: "{str(root / 'data').replace(chr(92), chr(92) * 2)}"
  screenshot_dir: "{str(root / 'shots').replace(chr(92), chr(92) * 2)}"
  log_level: "INFO"
""",
                encoding="utf-8",
            )

            env = dict(os.environ)
            env["PYTHONPATH"] = str(repo_root / "src")
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "autoarkknights",
                "mcp",
                "-c",
                str(cfg_file),
                "--mock",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            assert proc.stdin is not None and proc.stdout is not None

            async def rpc(req: dict[str, Any]) -> dict[str, Any]:
                proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
                await proc.stdin.drain()
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)
                self.assertTrue(line, "Unexpected EOF from MCP stdio subprocess")
                return json.loads(line.decode("utf-8"))

            try:
                # 1. initialize
                init_resp = await rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "dsh-test-client", "version": "1.0.0"},
                        },
                    }
                )
                self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
                self.assertEqual(init_resp["result"]["serverInfo"]["name"], "autoarkknights")
                self.assertIn("instructions", init_resp["result"])

                # 2. notifications/initialized (must not emit any response)
                proc.stdin.write(
                    (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode("utf-8")
                )
                await proc.stdin.drain()

                # 3. ping
                ping_resp = await rpc({"jsonrpc": "2.0", "id": 2, "method": "ping"})
                self.assertEqual(ping_resp["result"], {})

                # 4. tools/list
                list_resp = await rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
                tool_names = {t["name"] for t in list_resp["result"]["tools"]}
                self.assertEqual(len(tool_names), 20)
                self.assertIn("screen_capture", tool_names)
                self.assertIn("screen_tap_text", tool_names)
                self.assertIn("task_wait", tool_names)
                self.assertIn("system_time_and_schedule", tool_names)
                self.assertIn("arknights_check_maa_update", tool_names)
                self.assertIn("arknights_update_maa", tool_names)

                # 5. tools/call screen_capture defaults to OCR-only (no image in LLM context)
                shot_resp = await rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "screen_capture",
                            "arguments": {},
                        },
                    }
                )
                shot_res = shot_resp["result"]
                self.assertFalse(shot_res["isError"])
                content = shot_res["content"]
                self.assertEqual(len(content), 1)
                self.assertEqual(content[0]["type"], "text")
                shot_meta = json.loads(content[0]["text"])
                self.assertFalse(shot_meta["image_included"])
                self.assertTrue(shot_meta["ocr"]["ok"])
                self.assertTrue(any(item["text"] == "START ACTION" for item in shot_meta["ocr"]["items"]))
                self.assertNotIn("bbox_norm", shot_meta["ocr"]["items"][0])

                # 5a. explicit include_image=True returns native ImageContent on demand
                img_shot_resp = await rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 40,
                        "method": "tools/call",
                        "params": {
                            "name": "screen_capture",
                            "arguments": {"include_image": True},
                        },
                    }
                )
                img_content = img_shot_resp["result"]["content"]
                self.assertEqual(len(img_content), 2)
                self.assertTrue(json.loads(img_content[0]["text"])["image_included"])
                self.assertEqual(img_content[1]["type"], "image")
                self.assertEqual(img_content[1]["mimeType"], "image/jpeg")
                self.assertGreater(len(base64.b64decode(img_content[1]["data"])), 100)

                # 5b. tools/call screen_tap_text clicks OCR button directly and returns OCR-only after_screen by default
                tap_resp = await rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 41,
                        "method": "tools/call",
                        "params": {
                            "name": "screen_tap_text",
                            "arguments": {"text": "start action"},
                        },
                    }
                )
                tap_res = tap_resp["result"]
                self.assertFalse(tap_res["isError"])
                self.assertEqual(len(tap_res["content"]), 1)
                tap_meta = json.loads(tap_res["content"][0]["text"])
                self.assertTrue(tap_meta["matched"])
                self.assertEqual(tap_meta["resolution"], "1280x720")
                self.assertIn("after_screen", tap_meta)
                self.assertFalse(tap_meta["after_screen"]["image_included"])
                self.assertTrue(tap_meta["after_screen"]["ocr"]["ok"])

                # 6. tools/call arknights_run_daily (native MAA.exe runner in mock mode) + task_wait
                daily_resp = await rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "arknights_run_daily",
                            "arguments": {},
                        },
                    }
                )
                daily_data = json.loads(daily_resp["result"]["content"][0]["text"])
                self.assertTrue(daily_data["started"])
                self.assertEqual(daily_data["runner"], "maa_exe")
                task_id = daily_data["task_id"]

                wait_resp = await rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {
                            "name": "task_wait",
                            "arguments": {"task_id": task_id, "timeout_seconds": 10, "capture_screenshot": True},
                        },
                    }
                )
                wait_content = wait_resp["result"]["content"]
                self.assertEqual(len(wait_content), 1)
                wait_data = json.loads(wait_content[0]["text"])
                self.assertTrue(wait_data["completed"])
                self.assertEqual(wait_data["task"]["status"], "succeeded")
                self.assertTrue(Path(wait_data["screenshot_path"]).is_file())
                self.assertFalse(wait_data["image_included"])
                self.assertTrue(wait_data["ocr"]["ok"])

                # 6b. task_wait with explicit include_image=True attaches settlement image on demand
                wait_img_resp = await rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 61,
                        "method": "tools/call",
                        "params": {
                            "name": "task_wait",
                            "arguments": {
                                "task_id": task_id,
                                "timeout_seconds": 10,
                                "capture_screenshot": True,
                                "include_image": True,
                            },
                        },
                    }
                )
                self.assertEqual(len(wait_img_resp["result"]["content"]), 2)
                self.assertEqual(wait_img_resp["result"]["content"][1]["type"], "image")

                # 7. tools/call system_time_and_schedule
                time_resp = await rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {"name": "system_time_and_schedule", "arguments": {}},
                    }
                )
                time_data = json.loads(time_resp["result"]["content"][0]["text"])
                self.assertIn("local_iso", time_data)
                self.assertTrue(time_data["scheduled_task"]["exists"])
            finally:
                proc.stdin.close()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()

    async def test_mcp_streamable_http_auth_and_calls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = AppConfig()
            cfg.arknights.mock_mode = True
            cfg.arknights.maa_dir = str(root / "maa")
            cfg.arknights.copilot_cache_dir = str(root / "copilots")
            cfg.runtime.data_dir = str(root / "data")
            cfg.runtime.screenshot_dir = str(root / "shots")
            cfg.ensure_directories()

            registry = ToolRegistry()
            task_mgr = TaskManager()
            registry.register_plugin(ArknightsPlugin(cfg, task_mgr))
            handler = MCPProtocolHandler(registry)

            server = StreamableHTTPMCPServer(
                handler,
                host="127.0.0.1",
                port=0,
                path="/mcp",
                auth_token="mcp-secret-token",
            )
            await server.start()
            base_url = f"http://127.0.0.1:{server.bound_port}"

            try:
                async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
                    # Health check
                    r_health = await client.get(f"{base_url}/healthz")
                    self.assertEqual(r_health.status_code, 200)
                    self.assertEqual(r_health.json()["status"], "ok")

                    # Missing / wrong auth rejected with 401
                    r_unauth = await client.post(
                        f"{base_url}/mcp",
                        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                    )
                    self.assertEqual(r_unauth.status_code, 401)

                    headers = {"Authorization": "Bearer mcp-secret-token"}

                    # initialize
                    r_init = await client.post(
                        f"{base_url}/mcp",
                        headers=headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {"protocolVersion": "2025-03-26"},
                        },
                    )
                    self.assertEqual(r_init.status_code, 200)
                    self.assertIn("mcp-session-id", {k.lower() for k in r_init.headers.keys()})

                    # notification returns 202 Accepted
                    r_notif = await client.post(
                        f"{base_url}/mcp",
                        headers=headers,
                        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    )
                    self.assertEqual(r_notif.status_code, 202)

                    # tools/call emulator_status
                    r_call = await client.post(
                        f"{base_url}/mcp",
                        headers=headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {"name": "emulator_status", "arguments": {}},
                        },
                    )
                    self.assertEqual(r_call.status_code, 200)
                    body = r_call.json()
                    self.assertFalse(body["result"]["isError"])
                    status_json = json.loads(body["result"]["content"][0]["text"])
                    self.assertTrue(status_json["adb_connected"])
                    # tools/call screen_capture(send_to_qq=True) forwards clean image to user without LLM image bloat
                    forwarded_user_imgs: list[Any] = []

                    async def _on_user_imgs(imgs: list[Any]) -> None:
                        forwarded_user_imgs.extend(imgs)

                    handler._on_user_images = _on_user_imgs
                    r_shot = await client.post(
                        f"{base_url}/mcp",
                        headers=headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {"name": "screen_capture", "arguments": {"send_to_qq": True}},
                        },
                    )
                    self.assertEqual(r_shot.status_code, 200)
                    shot_body = r_shot.json()["result"]
                    self.assertFalse(shot_body["isError"])
                    self.assertEqual(len(shot_body["content"]), 1)  # Zero LLM ImageContent
                    self.assertEqual(len(forwarded_user_imgs), 1)
                    self.assertTrue(json.loads(shot_body["content"][0]["text"])["sent_to_qq"])
            finally:
                await task_mgr.shutdown()
                await server.stop()


if __name__ == "__main__":
    unittest.main()
