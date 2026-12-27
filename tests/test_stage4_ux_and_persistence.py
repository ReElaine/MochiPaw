from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mochipaw.bot.qq_official import OfficialQQMessage
from mochipaw.bridge.service import AcpQQBridgeService
from mochipaw.config import (
    AcpBridgeConfig,
    AppConfig,
    ArknightsConfig,
    QQOfficialConfig,
    RoomConfig,
    RuntimeConfig,
)
from mochipaw.core.task_manager import TaskManager, TaskStatus
from mochipaw.core.types import SessionContext
from mochipaw.game_hub import GameHubService
from mochipaw.games.arknights.maa_config import MaaConfigManager
from mochipaw.games.arknights.plugin import ArknightsPlugin
from mochipaw.room import RoomClient, RoomHTTPServer, RoomHub, RoomStore


class _DummyChannel:
    effective_streaming_enabled = False
    stream_messages_supported = False
    effective_markdown_mode = "auto"
    native_markdown_supported = False

    def start_background(self) -> None:
        pass

    async def close(self) -> None:
        pass


class Stage4UxUndoAndPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_help_status_and_room_status_tiered_views(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r_store = RoomStore(root / "rooms")
            r_hub = RoomHub(r_store, coalesce_window_ms=0)
            r_hub.register("main", member_id="neko", display_name="Gemini", role="lead")
            r_hub.register("main", member_id="dragon", display_name="Chatgpt", role="member")
            r_srv = RoomHTTPServer(r_hub, host="127.0.0.1", port=0, auth_token="rtok")
            await r_srv.start()
            r_client = RoomClient(f"http://127.0.0.1:{r_srv.bound_port}", token="rtok")
            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=False, mock_mode=True),
                    qq_official=QQOfficialConfig(allowed_openids=["U1"], group_enabled=True, allowed_group_openids=["G1"]),
                    acp_bridge=AcpBridgeConfig(
                        backend="codex",
                        mcp_enabled=False,
                        sessions_file=str(root / "sessions.json"),
                    ),
                    room=RoomConfig(
                        enabled=True,
                        hub_url=f"http://127.0.0.1:{r_srv.bound_port}",
                        token="rtok",
                        default_room_id="main",
                        group_bindings={"G1": "main"},
                    ),
                    runtime=RuntimeConfig(data_dir=str(root / "data")),
                )
                svc = AcpQQBridgeService(
                    config=cfg,
                    config_path=root / "config.yaml",
                    channel=_DummyChannel(),  # type: ignore[arg-type]
                    room_client=r_client,
                )

                # 1. /help is concise & links to /help admin
                h_basic = await svc._handle_quick_command(OfficialQQMessage(msg_id="h1", user_openid="U1", text="/help"))
                assert h_basic is not None
                self.assertIn("/model", h_basic)
                self.assertIn("/status [detail]", h_basic)
                self.assertIn("/help admin", h_basic)
                self.assertNotIn("/autocompact", h_basic)
                self.assertNotIn("/stream", h_basic)

                h_admin = await svc._handle_quick_command(OfficialQQMessage(msg_id="h2", user_openid="U1", text="/help admin"))
                assert h_admin is not None
                self.assertIn("/backend", h_admin)
                self.assertIn("/undo", h_admin)
                self.assertIn("/autocompact", h_admin)
                self.assertIn("/update", h_admin)

                # 2. /status default hides dev jargon; /status detail reveals full diagnostics
                st_basic = await svc._handle_quick_command(OfficialQQMessage(msg_id="s1", user_openid="U1", text="/status"))
                assert st_basic is not None
                self.assertIn("Codex", st_basic)
                self.assertIn("/status detail", st_basic)
                self.assertIn("2/2 在线", st_basic)
                self.assertNotIn("自动回调计数", st_basic)
                self.assertNotIn("ID=", st_basic)

                st_detail = await svc._handle_quick_command(OfficialQQMessage(msg_id="s2", user_openid="U1", text="/status detail"))
                assert st_detail is not None
                self.assertIn("自动回调计数", st_detail)
                self.assertIn("ID=", st_detail)
                self.assertIn("自动压缩:", st_detail)

                # 3. /room status concise vs /room status detail
                rs_basic = await svc._handle_quick_command(
                    OfficialQQMessage(msg_id="r1", user_openid="U1", group_openid="G1", chat_type="group", is_mention_me=True, text="/room status")
                )
                assert rs_basic is not None
                self.assertIn("共享房间：main", rs_basic)
                self.assertIn("Gemini", rs_basic)
                self.assertNotIn("last_seq=", rs_basic)
                self.assertNotIn("seen=", rs_basic)
                self.assertIn("/room status detail", rs_basic)

                rs_detail = await svc._handle_quick_command(
                    OfficialQQMessage(msg_id="r2", user_openid="U1", group_openid="G1", chat_type="group", is_mention_me=True, text="/room status detail")
                )
                assert rs_detail is not None
                self.assertIn("last_seq=", rs_detail)
                self.assertIn("seen=", rs_detail)
            finally:
                await r_client.close()
                await r_srv.stop()

    async def test_new_and_undo_session_restore_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sessions_path = root / "sessions.json"
            cfg = AppConfig(
                arknights=ArknightsConfig(enabled=False, mock_mode=True),
                qq_official=QQOfficialConfig(allowed_openids=["U1"]),
                acp_bridge=AcpBridgeConfig(
                    backend="codex",
                    mcp_enabled=False,
                    sessions_file=str(sessions_path),
                    prewarm_on_startup=False,
                ),
                runtime=RuntimeConfig(data_dir=str(root / "data")),
            )
            svc = AcpQQBridgeService(
                config=cfg,
                config_path=root / "config.yaml",
                channel=_DummyChannel(),  # type: ignore[arg-type]
            )
            # Seed an existing conversation ID
            conv_key = svc.acp._conv_storage_key("U1", "", backend="codex")
            svc.acp._conversations[conv_key] = "conv_important_123"
            svc.acp._save_sessions()

            # /new archives previous conversation and hints /undo
            r_new = await svc._handle_quick_command(OfficialQQMessage(msg_id="n1", user_openid="U1", text="/new"))
            assert r_new is not None
            self.assertIn("/undo", r_new)
            self.assertIsNone(svc.acp.get_conversation_id("U1"))

            # Verify persisted on disk
            saved = json.loads(sessions_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["previous_conversations"][conv_key], ["conv_important_123"])

            # /undo restores exact conversation ID
            r_undo = await svc._handle_quick_command(OfficialQQMessage(msg_id="n2", user_openid="U1", text="/undo"))
            assert r_undo is not None
            self.assertIn("已撤回 /new", r_undo)
            self.assertEqual(svc.acp.get_conversation_id("U1"), "conv_important_123")

            # Second /undo when stack is empty warns cleanly
            r_empty = await svc._handle_quick_command(OfficialQQMessage(msg_id="n3", user_openid="U1", text="/undo"))
            assert r_empty is not None
            self.assertIn("没有可撤回", r_empty)

    async def test_maa_config_backup_list_restore_and_path_traversal_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            maa_dir = Path(td) / "MAA"
            cfg_file = maa_dir / "config" / "gui.new.json"
            cfg_file.parent.mkdir(parents=True, exist_ok=True)
            initial = {
                "Current": "Default",
                "Configurations": {
                    "Default": {
                        "TaskQueue": [
                            {"TaskType": "Fight", "Name": "理智作战", "IsEnable": True, "StagePlan": ["1-7"]},
                            {"TaskType": "Mall", "Name": "信用商店", "IsEnable": True},
                        ]
                    }
                },
            }
            cfg_file.write_text(json.dumps(initial, ensure_ascii=False, indent=2), encoding="utf-8")

            mgr = MaaConfigManager(maa_dir, guard_maa_gui_process=False)
            self.assertEqual(mgr.list_backups(), [])

            # Modify fight stages -> creates .bak backup
            upd = mgr.set_fight_stages(["DS-8", "CE-6"])
            self.assertEqual(upd["new_stage_plan"], ["DS-8", "CE-6"])
            summary_after = mgr.get_summary()
            self.assertGreaterEqual(len(summary_after["recent_backups"]), 1)

            # Path traversal rejected
            with self.assertRaises(ValueError):
                mgr.restore_backup("../gui.new.json")
            with self.assertRaises(ValueError):
                mgr.restore_backup("not_a_mochipaw_backup.json")

            # Tool-level action="restore" rolls back to ["1-7"] and creates pre-restore safety backup
            app_cfg = AppConfig(
                arknights=ArknightsConfig(enabled=True, maa_dir=str(maa_dir), mock_mode=True, guard_maa_gui_process=False),
                runtime=RuntimeConfig(data_dir=str(Path(td) / "data"), screenshot_dir=str(Path(td) / "shots")),
            )
            plugin = ArknightsPlugin(app_cfg, TaskManager())
            res = await plugin._tool_maa_config({"action": "restore"}, SessionContext(session_id="test"))
            self.assertFalse(res.is_error)
            self.assertTrue(res.output["restored_from"].endswith(".bak"))
            self.assertTrue(Path(res.output["pre_restore_backup"]).is_file())

            reloaded = mgr.get_summary()
            fight_task = next(t for t in reloaded["tasks"] if t["task_type"] == "Fight")
            self.assertEqual(fight_task["stage_plan"], ["1-7"])

    async def test_task_manager_and_game_hub_persist_task_history_across_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hist_file = root / "task_history.jsonl"

            # Instance 1 runs a task to completion
            tm1 = TaskManager(history_file=hist_file, max_history=20)

            async def _job(rec: object, _ev: asyncio.Event) -> str:
                return "完成 3 关日常"

            r1 = tm1.start_background_task(
                "arknights_daily",
                _job,
                SessionContext(session_id="gamehub:neko"),
                metadata={"settlement_screenshot_path": str(root / "shot.png")},
            )
            await tm1.wait_for_task(r1.task_id, timeout_seconds=5.0)
            self.assertEqual(r1.status, TaskStatus.SUCCEEDED)
            self.assertTrue(hist_file.is_file())

            # Instance 2 restarts cold and reloads history + continues sequence without ID collision
            tm2 = TaskManager(history_file=hist_file, max_history=20)
            recent = tm2.list_recent(limit=5)
            self.assertEqual(len(recent), 1)
            self.assertEqual(recent[0]["task_id"], "t_0001")
            self.assertEqual(recent[0]["name"], "arknights_daily")
            self.assertEqual(recent[0]["result_summary"], "完成 3 关日常")

            r2 = tm2.start_background_task("next_run", _job, SessionContext(session_id="gamehub:dragon"))
            await tm2.wait_for_task(r2.task_id, timeout_seconds=5.0)
            self.assertEqual(r2.task_id, "t_0002")

            # GameHubService automatically wires history_file into runtime.data_dir
            gcfg = AppConfig(
                arknights=ArknightsConfig(enabled=False, mock_mode=True),
                runtime=RuntimeConfig(data_dir=str(root), screenshot_dir=str(root / "shots")),
            )
            gh = GameHubService(config=gcfg, include_host_device=True)
            st = gh.status_payload()
            self.assertEqual(len(st["recent_tasks"]), 2)
            self.assertEqual(st["recent_tasks"][0]["task_id"], "t_0002")


if __name__ == "__main__":
    unittest.main()
