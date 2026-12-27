from __future__ import annotations

import asyncio
import contextlib
import http.client
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mochipaw.bot.qq_official import OfficialQQMessage
from mochipaw.bridge.lifecycle import GitUpdateResult
from mochipaw.bridge.service import AcpQQBridgeService
from mochipaw.cli_wizard import run_init_wizard
from mochipaw.config import (
    AcpBridgeConfig,
    AppConfig,
    ArknightsConfig,
    GameHubConfig,
    QQOfficialConfig,
    RoomConfig,
    RuntimeConfig,
    load_config,
)
from mochipaw.core.types import SessionContext
from mochipaw.game_hub import GameHubClient, GameHubHTTPServer, GameHubService
from mochipaw.main import main as cli_main
from mochipaw.room import RoomClient, RoomHTTPServer, RoomHub, RoomStore


class CLIInitAndCheckTests(unittest.TestCase):
    def test_missing_config_and_invalid_yaml_return_1_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "nope.yaml"
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc = cli_main(["check", "-c", str(missing)])
            self.assertEqual(rc, 1)
            err_txt = err_buf.getvalue()
            self.assertIn("未找到配置文件", err_txt)
            self.assertIn("mochipaw init", err_txt)
            self.assertNotIn("Traceback", err_txt)

            bad_yaml = Path(td) / "bad.yaml"
            bad_yaml.write_text("qq_official:\n  app_id: [unclosed\n", encoding="utf-8")
            err_buf2 = io.StringIO()
            with contextlib.redirect_stderr(err_buf2):
                rc2 = cli_main(["check", "-c", str(bad_yaml)])
            self.assertEqual(rc2, 1)
            err_txt2 = err_buf2.getvalue()
            self.assertIn("YAML 语法错误", err_txt2)
            self.assertNotIn("Traceback", err_txt2)

    def test_init_non_interactive_and_overwrite_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.yaml"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli_main(["init", "-c", str(cfg_path), "--non-interactive"])
            self.assertEqual(rc, 0)
            self.assertTrue(cfg_path.is_file())

            loaded = load_config(cfg_path)
            self.assertEqual(loaded.qq_official.allowed_openids, [])
            self.assertTrue(len(loaded.acp_bridge.mcp_token) >= 20)

            # Second run without --force refuses to overwrite
            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                rc2 = cli_main(["init", "-c", str(cfg_path), "--non-interactive"])
            self.assertEqual(rc2, 1)
            self.assertIn("--force", out2.getvalue())

            # With --force succeeds
            out3 = io.StringIO()
            with contextlib.redirect_stdout(out3):
                rc3 = cli_main(["init", "-c", str(cfg_path), "--non-interactive", "--force"])
            self.assertEqual(rc3, 0)

    def test_init_interactive_writes_secrets_to_dotenv_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.yaml"
            answers = iter(["codex", "APP_12345", "SECRET_XYZ", "OPENID_ADMIN_1", "n"])
            outputs: list[str] = []
            saved_env = {k: os.environ.get(k) for k in ("QQ_BOT_APP_ID", "QQ_BOT_CLIENT_SECRET")}
            try:
                os.environ.pop("QQ_BOT_APP_ID", None)
                os.environ.pop("QQ_BOT_CLIENT_SECRET", None)
                rc = run_init_wizard(
                    cfg_path,
                    input_fn=lambda _p: next(answers),
                    output_fn=outputs.append,
                )
                self.assertEqual(rc, 0)
                raw_yaml = cfg_path.read_text(encoding="utf-8")
                self.assertNotIn("SECRET_XYZ", raw_yaml)
                self.assertNotIn("APP_12345", raw_yaml)
                self.assertIn("${QQ_BOT_CLIENT_SECRET:-}", raw_yaml)

                env_path = Path(td) / ".env"
                self.assertTrue(env_path.is_file())
                env_txt = env_path.read_text(encoding="utf-8")
                self.assertIn("QQ_BOT_APP_ID=APP_12345", env_txt)
                self.assertIn("QQ_BOT_CLIENT_SECRET=SECRET_XYZ", env_txt)

                loaded = load_config(cfg_path)
                self.assertEqual(loaded.acp_bridge.backend, "codex")
                self.assertEqual(loaded.qq_official.app_id, "APP_12345")
                self.assertEqual(loaded.qq_official.client_secret, "SECRET_XYZ")
                self.assertEqual(loaded.qq_official.allowed_openids, ["OPENID_ADMIN_1"])
                self.assertFalse(loaded.arknights.enabled)
            finally:
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_check_and_doctor_exit_codes_and_flag_positions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.yaml"
            cfg_path.write_text(
                (
                    "qq_official:\n"
                    '  app_id: ""\n'
                    '  client_secret: ""\n'
                    "  allowed_openids: []\n"
                    "acp_bridge:\n"
                    '  backend: "agy"\n'
                    '  agy_bin: "definitely_missing_agy_binary_xyz"\n'
                    "arknights:\n"
                    "  enabled: false\n"
                    "runtime:\n"
                    f'  data_dir: "{str(Path(td) / "data").replace(chr(92), chr(92) * 2)}"\n'
                ),
                encoding="utf-8",
            )
            out1 = io.StringIO()
            with contextlib.redirect_stdout(out1):
                rc_prod = cli_main(["check", "-c", str(cfg_path)])
            self.assertEqual(rc_prod, 1)
            self.assertIn("[ERR]", out1.getvalue())

            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                rc_doc = cli_main(["doctor", "-c", str(cfg_path)])
            self.assertEqual(rc_doc, 1)

            # Both subcommand-after and legacy flags-before positions work in --mock mode (returns 0)
            out3 = io.StringIO()
            with contextlib.redirect_stdout(out3):
                rc_mock_1 = cli_main(["check", "--mock", "-c", str(cfg_path)])
            self.assertEqual(rc_mock_1, 0)

            out4 = io.StringIO()
            with contextlib.redirect_stdout(out4):
                rc_mock_2 = cli_main(["-c", str(cfg_path), "--mock", "doctor"])
            self.assertEqual(rc_mock_2, 0)


class HubAdminRestartTests(unittest.IsolatedAsyncioTestCase):
    async def test_game_hub_admin_restart_auth_blocker_and_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                arknights=ArknightsConfig(enabled=False, mock_mode=True),
                runtime=RuntimeConfig(data_dir=td, screenshot_dir=str(Path(td) / "shots")),
            )
            svc = GameHubService(config=cfg, include_host_device=True)
            await svc.startup()
            restarted = asyncio.Event()
            srv = GameHubHTTPServer(
                svc,
                host="127.0.0.1",
                port=0,
                auth_token="game-admin-tok",
                on_restart_requested=restarted.set,
                startup_commit="abc1234",
            )
            await srv.start()
            client = GameHubClient(f"http://127.0.0.1:{srv.bound_port}/mcp", token="game-admin-tok")
            try:
                hz = await client.healthz()
                self.assertEqual(hz.get("commit"), "abc1234")
                self.assertTrue(hz.get("restart_supported"))

                # Raw HTTP checks: unauthenticated -> 401; cross-origin -> 403
                def _raw_post(headers: dict[str, str]) -> int:
                    conn = http.client.HTTPConnection("127.0.0.1", srv.bound_port, timeout=5)
                    try:
                        conn.request("POST", "/v1/admin/restart", body=b"{}", headers=headers)
                        return conn.getresponse().status
                    finally:
                        conn.close()

                self.assertEqual(await asyncio.to_thread(_raw_post, {"Content-Type": "application/json"}), 401)
                self.assertEqual(
                    await asyncio.to_thread(
                        _raw_post,
                        {
                            "Origin": "https://evil.example",
                            "Authorization": "Bearer game-admin-tok",
                            "Content-Type": "application/json",
                        },
                    ),
                    403,
                )

                # Start a dummy long-running task -> non-force restart must return blocked=True (409)
                release = asyncio.Event()

                async def _worker(_rec: object, _cancel: asyncio.Event) -> dict[str, object]:
                    await release.wait()
                    return {"done": True}

                rec = svc.task_manager.start_background_task(
                    "mock_daily",
                    _worker,
                    SessionContext(session_id="test:game"),
                )
                try:
                    blocked = await client.restart(force=False)
                    self.assertFalse(blocked.get("ok"))
                    self.assertTrue(blocked.get("blocked"))
                    self.assertFalse(restarted.is_set())

                    # Force restart succeeds and schedules callback
                    ok_res = await client.restart(force=True)
                    self.assertTrue(ok_res.get("ok"))
                    self.assertTrue(ok_res.get("restarting"))
                    await asyncio.wait_for(restarted.wait(), timeout=2.0)
                    self.assertTrue(srv.restart_requested)
                finally:
                    release.set()
                    await svc.task_manager.cancel_task(rec.task_id)
            finally:
                await client.close()
                await srv.stop()
                await svc.shutdown()

    async def test_room_hub_admin_restart_auth_blocker_and_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(store, coalesce_window_ms=0)
            restarted = asyncio.Event()
            srv = RoomHTTPServer(
                hub,
                host="127.0.0.1",
                port=0,
                auth_token="room-admin-tok",
                on_restart_requested=restarted.set,
                startup_commit="def5678",
            )
            await srv.start()
            client = RoomClient(f"http://127.0.0.1:{srv.bound_port}", token="room-admin-tok")
            try:
                hz = await client.healthz()
                self.assertEqual(hz.get("commit"), "def5678")
                self.assertTrue(hz.get("restart_supported"))

                # Unauthenticated -> 401
                def _raw_post(headers: dict[str, str]) -> int:
                    conn = http.client.HTTPConnection("127.0.0.1", srv.bound_port, timeout=5)
                    try:
                        conn.request("POST", "/v1/admin/restart", body=b"{}", headers=headers)
                        return conn.getresponse().status
                    finally:
                        conn.close()

                self.assertEqual(await asyncio.to_thread(_raw_post, {"Content-Type": "application/json"}), 401)
                self.assertEqual(
                    await asyncio.to_thread(
                        _raw_post,
                        {
                            "Origin": "https://evil.example",
                            "Authorization": "Bearer room-admin-tok",
                            "Content-Type": "application/json",
                        },
                    ),
                    403,
                )

                # Simulate an active job -> non-force restart blocked
                hub.register("main", member_id="neko", display_name="Gemini", role="lead")
                hub.ingest("main", member_id="neko", sender_openid="U1", text="你好", msg_id="m1")
                blocked = await client.restart(force=False)
                self.assertFalse(blocked.get("ok"))
                self.assertTrue(blocked.get("blocked"))
                self.assertFalse(restarted.is_set())

                # Force restart succeeds and triggers callback
                ok_res = await client.restart(force=True)
                self.assertTrue(ok_res.get("ok"))
                await asyncio.wait_for(restarted.wait(), timeout=2.0)
                self.assertTrue(srv.restart_requested)
            finally:
                await client.close()
                await srv.stop()


class _DummyChannel:
    effective_streaming_enabled = False
    stream_messages_supported = False
    effective_markdown_mode = "text"
    native_markdown_supported = False

    def start_background(self) -> None:
        pass

    async def close(self) -> None:
        pass


class CoordinatedUpdateAndStopErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_update_restarts_stale_sibling_bot_and_coordinates_hubs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Spin up both GameHub and RoomHub with old commit
            g_cfg = AppConfig(
                arknights=ArknightsConfig(enabled=False, mock_mode=True),
                runtime=RuntimeConfig(data_dir=str(root / "game_data"), screenshot_dir=str(root / "shots")),
            )
            g_svc = GameHubService(config=g_cfg, include_host_device=True)
            await g_svc.startup()
            g_restarted = asyncio.Event()
            g_srv = GameHubHTTPServer(
                g_svc,
                host="127.0.0.1",
                port=0,
                auth_token="gtok",
                on_restart_requested=g_restarted.set,
                startup_commit="old1111",
            )
            await g_srv.start()

            r_store = RoomStore(root / "rooms")
            r_hub = RoomHub(r_store, coalesce_window_ms=0)
            r_restarted = asyncio.Event()
            r_srv = RoomHTTPServer(
                r_hub,
                host="127.0.0.1",
                port=0,
                auth_token="rtok",
                on_restart_requested=r_restarted.set,
                startup_commit="old1111",
            )
            await r_srv.start()

            g_client = GameHubClient(f"http://127.0.0.1:{g_srv.bound_port}/mcp", token="gtok")
            r_client = RoomClient(f"http://127.0.0.1:{r_srv.bound_port}", token="rtok")
            try:
                bot_cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=False, mock_mode=True),
                    qq_official=QQOfficialConfig(allowed_openids=["ADMIN_1"]),
                    acp_bridge=AcpBridgeConfig(
                        backend="codex",
                        mcp_enabled=False,
                        sessions_file=str(root / "sessions.json"),
                        agy_plugin_sync=False,
                    ),
                    room=RoomConfig(enabled=True, hub_url=f"http://127.0.0.1:{r_srv.bound_port}", token="rtok"),
                    game_hub=GameHubConfig(enabled=True, url=f"http://127.0.0.1:{g_srv.bound_port}/mcp", token="gtok"),
                    runtime=RuntimeConfig(data_dir=str(root / "bot_data")),
                )

                async def _fake_pull(_repo: Path) -> GitUpdateResult:
                    # Simulate another sibling bot already pulled on disk -> updated=False, new_commit=new2222
                    return GitUpdateResult(
                        ok=True,
                        updated=False,
                        old_commit="new2222",
                        new_commit="new2222",
                        new_oneline="new2222 feat: already pulled by sibling",
                    )

                svc = AcpQQBridgeService(
                    config=bot_cfg,
                    config_path=root / "config.yaml",
                    repo_dir=root,
                    channel=_DummyChannel(),  # type: ignore[arg-type]
                    room_client=r_client,
                    game_client=g_client,
                    git_pull_override=_fake_pull,
                )
                # Force startup_commit to simulate running old code while disk HEAD is already new2222
                svc._startup_commit = "old1111"

                msg = OfficialQQMessage(msg_id="m_upd", user_openid="ADMIN_1", text="/update")
                reply = await svc._handle_quick_command(msg)
                assert reply is not None
                self.assertNotIn("无需重启", reply)
                self.assertIn("old1111", reply)
                self.assertIn("new2222", reply)
                self.assertIn("GameHub：✅ 已同步触发重启", reply)
                self.assertIn("RoomHub：✅ 已同步触发重启", reply)
                self.assertTrue(svc._pending_restart_trigger)

                await asyncio.wait_for(g_restarted.wait(), timeout=2.0)
                await asyncio.wait_for(r_restarted.wait(), timeout=2.0)
            finally:
                await g_client.close()
                await r_client.close()
                await g_srv.stop()
                await g_svc.shutdown()
                await r_srv.stop()

    async def test_stop_reports_explicit_warnings_when_hubs_unreachable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Clients pointing to unreachable mock failures
            g_client = mock.AsyncMock()
            g_client.stop_tasks.side_effect = RuntimeError("connection refused")
            r_client = mock.AsyncMock()
            r_client.control.side_effect = TimeoutError("hub timeout")

            bot_cfg = AppConfig(
                arknights=ArknightsConfig(enabled=False, mock_mode=True),
                qq_official=QQOfficialConfig(
                    allowed_openids=["ADMIN_1"],
                    group_enabled=True,
                    allowed_group_openids=["G1"],
                ),
                acp_bridge=AcpBridgeConfig(
                    backend="codex",
                    mcp_enabled=False,
                    sessions_file=str(root / "sessions.json"),
                ),
                room=RoomConfig(enabled=True, default_room_id="main", group_bindings={"G1": "main"}),
                game_hub=GameHubConfig(enabled=True),
                runtime=RuntimeConfig(data_dir=str(root / "bot_data")),
            )
            svc = AcpQQBridgeService(
                config=bot_cfg,
                config_path=root / "config.yaml",
                channel=_DummyChannel(),  # type: ignore[arg-type]
                room_client=r_client,
                game_client=g_client,
            )
            msg = OfficialQQMessage(
                msg_id="m_stop",
                user_openid="ADMIN_1",
                group_openid="G1",
                chat_type="group",
                is_mention_me=True,
                text="/stop",
            )
            reply = await svc._handle_quick_command(msg)
            assert reply is not None
            self.assertIn("共享游戏执行器未响应", reply)
            self.assertIn("共享房间服务未响应", reply)
            self.assertNotIn("当前没有正在运行的后台任务或推理轮次", reply)


if __name__ == "__main__":
    unittest.main()
