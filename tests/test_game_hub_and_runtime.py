from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx

from mochipaw.bridge.codex_app_server import build_codex_app_server_command, build_codex_subprocess_env
from mochipaw.bridge.plugin_installer import install_agy_plugin
from mochipaw.bridge.providers.dsh import DshProvider
from mochipaw.bridge.service import AcpQQBridgeService
from mochipaw.bot.qq_official import OfficialQQMessage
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
from mochipaw.core.plugin import MochiPlugin
from mochipaw.core.registry import ToolRegistry, ToolSpec
from mochipaw.core.task_manager import TaskManager, TaskRecord
from mochipaw.core.types import SessionContext, ToolResult
from mochipaw.game_hub import GameHubClient, GameHubHTTPServer, GameHubService
from mochipaw.games.arknights.maa_logs import parse_gui_progress_line
from mochipaw.games.runtime import DESKTOP_FOREGROUND_LOCK, ExternalProcessRunner, emulator_device_lock


class _MockPCGamePlugin(MochiPlugin):
    """Minimal mock PC-native plugin to test multi-game emulator + PC foreground concurrency."""

    def __init__(self, task_manager: TaskManager) -> None:
        self.tasks = task_manager

    @property
    def name(self) -> str:
        return "mock_pc_game"

    @property
    def description(self) -> str:
        return "Mock PC native game plugin"

    def help_summary(self) -> str:
        return "托管 PC 原生游戏日常"

    def rules_text(self) -> str:
        return "MOCK_PC_GAME_RULE: PC 原生任务持有 desktop:foreground 锁。"

    def register_tools(self, registry: ToolRegistry) -> None:
        async def _run_pc(args: dict[str, Any], ctx: SessionContext) -> ToolResult:
            hold = float(args.get("hold_seconds", 0.3))

            async def _runner(rec: TaskRecord, cancel_ev: asyncio.Event) -> str:
                rec.add_progress("PC 客户端运行中")
                try:
                    await asyncio.wait_for(cancel_ev.wait(), timeout=hold)
                    return "PC 任务已中止"
                except asyncio.TimeoutError:
                    return "PC 日常已完成"

            rec = self.tasks.start_background_task(
                name="Mock PC 日常",
                runner=_runner,
                ctx=ctx,
                locks=[DESKTOP_FOREGROUND_LOCK],
            )
            return ToolResult(output={"started": True, "task_id": rec.task_id, "locks": rec.resource_locks})

        registry.register(
            ToolSpec(
                name="mock_pc_run",
                description="Run mock PC task holding desktop:foreground lock",
                parameters={"type": "object", "properties": {"hold_seconds": {"type": "number"}}},
                handler=_run_pc,
            )
        )


class _DummyChannel:
    def __init__(self) -> None:
        self.sent_texts: list[dict[str, Any]] = []
        self.sent_images: list[dict[str, Any]] = []
        self.effective_streaming_enabled = False
        self.stream_messages_supported = False
        self.native_markdown_supported = False
        self.effective_markdown_mode = "text"

    def start_background(self) -> None:
        pass

    async def close(self) -> None:
        pass

    def can_stream_c2c(self, *_args: Any, **_kwargs: Any) -> bool:
        return False

    def open_c2c_stream(self, *_args: Any, **_kwargs: Any) -> Any:
        return None

    async def send_c2c_text(self, openid: str, content: str, **kwargs: Any) -> dict[str, Any]:
        self.sent_texts.append({"openid": openid, "content": content, **kwargs})
        return {"id": f"m_{len(self.sent_texts)}"}

    async def send_c2c_markdown(self, openid: str, content: str, **kwargs: Any) -> dict[str, Any]:
        self.sent_texts.append({"openid": openid, "content": content, **kwargs})
        return {"id": f"m_{len(self.sent_texts)}"}

    async def send_c2c_image(self, openid: str, data: bytes, filename: str = "img.png", **kwargs: Any) -> dict[str, Any]:
        self.sent_images.append({"openid": openid, "size": len(data), "filename": filename, **kwargs})
        return {"id": f"img_{len(self.sent_images)}"}

    async def send_c2c_image_file(self, openid: str, path: Path | str, **kwargs: Any) -> dict[str, Any]:
        self.sent_images.append({"openid": openid, "path": str(path), **kwargs})
        return {"id": f"img_{len(self.sent_images)}"}


class GameHubAndRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_task_manager_resource_locks_emulator_vs_pc_concurrency_and_conflict(self) -> None:
        tm = TaskManager()
        ctx = SessionContext(session_id="s1", metadata={"caller_id": "dragon"})

        async def _sleeper(_rec: TaskRecord, cancel_ev: asyncio.Event) -> str:
            try:
                await asyncio.wait_for(cancel_ev.wait(), timeout=10.0)
            except asyncio.TimeoutError:
                pass
            return "done"

        emu_lock = emulator_device_lock(0)
        rec_emu = tm.start_background_task("Emulator Game A", _sleeper, ctx, locks=[emu_lock])
        self.assertEqual(rec_emu.resource_locks, [emu_lock])
        self.assertEqual(rec_emu.metadata.get("caller_id"), "dragon")

        # Same emulator lock must conflict
        with self.assertRaises(RuntimeError) as cm:
            tm.start_background_task("Emulator Game B", _sleeper, ctx, locks=[emu_lock])
        self.assertIn(emu_lock, str(cm.exception))

        # PC native game using desktop:foreground CAN run concurrently with background emulator task
        rec_pc = tm.start_background_task("PC Game", _sleeper, ctx, locks=[DESKTOP_FOREGROUND_LOCK])
        self.assertEqual(len(tm.active_tasks()), 2)
        self.assertEqual(set(tm.active_locks().keys()), {emu_lock, DESKTOP_FOREGROUND_LOCK})

        # Second PC native game must conflict on desktop:foreground
        with self.assertRaises(RuntimeError) as cm2:
            tm.start_background_task("PC Game 2", _sleeper, ctx, locks=[DESKTOP_FOREGROUND_LOCK])
        self.assertIn(DESKTOP_FOREGROUND_LOCK, str(cm2.exception))

        # Global wildcard lock conflicts while any lock is held
        with self.assertRaises(RuntimeError):
            tm.start_background_task("Global Maintenance", _sleeper, ctx, locks=["global"])

        stopped_cnt, msgs = await tm.cancel_all_tasks()
        self.assertEqual(stopped_cnt, 2)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(tm.active_tasks(), [])
        self.assertEqual(tm.active_locks(), {})

    async def test_external_process_runner_live_log_tail_and_stall_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log_file = root / "gui.log"
            log_file.write_text("[2026-12-22 10:00:00][INF] <1> old line\n", encoding="utf-8")

            worker_script = root / "fake_maa.py"
            worker_script.write_text(
                """
import sys, time
from pathlib import Path
p = Path(sys.argv[1])
mode = sys.argv[2]
if mode == "progress":
    with p.open("a", encoding="utf-8") as fh:
        fh.write("[2026-12-22 10:01:00][INF] <1> 开始任务: 自动公招\\n")
        fh.flush()
    time.sleep(0.18)
    with p.open("a", encoding="utf-8") as fh:
        fh.write("[2026-12-22 10:01:01][INF] <1> GetFightStage: selected 1-7\\n")
        fh.write("[2026-12-22 10:01:02][INF] <1> 完成任务: 自动公招\\n")
        fh.flush()
    time.sleep(0.18)
else:
    time.sleep(10.0)
""",
                encoding="utf-8",
            )

            seen_progress: list[str] = []
            runner = ExternalProcessRunner(
                [sys.executable, str(worker_script), str(log_file), "progress"],
                timeout_seconds=10.0,
                stall_timeout_seconds=3.0,
                log_file=log_file,
                log_tail_interval=0.06,
                log_line_parser=parse_gui_progress_line,
                on_progress=seen_progress.append,
            )
            res = await runner.run()
            self.assertEqual(res.exit_code, 0)
            self.assertFalse(res.timed_out)
            self.assertFalse(res.stalled)
            self.assertTrue(any("开始任务: 自动公招" in p for p in seen_progress))
            self.assertTrue(any("选中关卡: 1-7" in p for p in seen_progress))
            self.assertTrue(any("完成任务: 自动公招" in p for p in seen_progress))

            # Stall detection kills stuck process quickly without waiting for wall timeout
            stall_runner = ExternalProcessRunner(
                [sys.executable, str(worker_script), str(log_file), "hang"],
                timeout_seconds=10.0,
                stall_timeout_seconds=0.35,
                log_file=log_file,
                log_tail_interval=0.08,
            )
            stall_res = await stall_runner.run()
            self.assertTrue(stall_res.stalled)
            self.assertFalse(stall_res.timed_out)
            self.assertLess(stall_res.duration_seconds, 4.0)

    async def test_game_hub_standalone_multi_bot_mcp_locks_events_and_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = AppConfig(
                arknights=ArknightsConfig(
                    enabled=True,
                    mock_mode=True,
                    copilot_cache_dir=str(root / "copilots"),
                    gamedata_dir=str(root / "gamedata"),
                    plans_file=str(root / "plans.json"),
                    depot_cache_file=str(root / "depot.json"),
                ),
                runtime=RuntimeConfig(
                    data_dir=str(root / "game_data"),
                    screenshot_dir=str(root / "game_shots"),
                ),
                game_hub=GameHubConfig(host="127.0.0.1", port=0, path="/mcp", token="sec_game_tok"),
            )
            hub_svc = GameHubService(cfg, include_host_device=True)
            pc_plugin = _MockPCGamePlugin(hub_svc.task_manager)
            hub_svc.registry.register_plugin(pc_plugin)
            await hub_svc.startup()
            server = GameHubHTTPServer(
                hub_svc,
                host="127.0.0.1",
                port=0,
                path="/mcp",
                auth_token="sec_game_tok",
            )
            await server.start()
            try:
                base_url = f"http://127.0.0.1:{server.bound_port}"
                mcp_url = f"{base_url}/mcp"

                # Auth guard: /healthz open, /v1/meta rejects missing token
                async with httpx.AsyncClient(trust_env=False) as raw_http:
                    hz = await raw_http.get(f"{base_url}/healthz")
                    self.assertEqual(hz.status_code, 200)
                    self.assertEqual(hz.json()["server"], "mochipaw-game-hub")
                    unauth = await raw_http.get(f"{base_url}/v1/meta")
                    self.assertEqual(unauth.status_code, 401)

                c_dragon = GameHubClient(mcp_url, token="sec_game_tok")
                c_neko = GameHubClient(mcp_url, token="sec_game_tok")
                try:
                    meta = await c_dragon.meta()
                    self.assertTrue(meta["ok"])
                    self.assertIn("arknights_run_daily", meta["tool_names"])
                    self.assertIn("emulator_control", meta["tool_names"])
                    self.assertIn("screen_capture", meta["tool_names"])
                    self.assertIn("task_manage", meta["tool_names"])
                    self.assertIn("mock_pc_run", meta["tool_names"])
                    self.assertIn("MOCK_PC_GAME_RULE", meta["rules_text"])
                    self.assertEqual(Path(meta["screenshot_dir"]), (root / "game_shots").resolve())

                    # Bind dragon's QQ context and call MCP tool as dragon
                    await c_dragon.bind_context(
                        "dragon",
                        session_key="room:main",
                        openid="U_DRAGON",
                        group_openid="G_DRAGON",
                        room_id="main",
                    )
                    await c_neko.bind_context(
                        "neko",
                        session_key="room:main",
                        openid="U_NEKO",
                        group_openid="G_NEKO",
                        room_id="main",
                    )

                    async def _mcp_call(caller: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
                        async with httpx.AsyncClient(trust_env=False) as cli:
                            resp = await cli.post(
                                mcp_url,
                                headers={
                                    "Authorization": "Bearer sec_game_tok",
                                    "X-MochiPaw-Caller": caller,
                                },
                                json={
                                    "jsonrpc": "2.0",
                                    "id": 1,
                                    "method": "tools/call",
                                    "params": {"name": tool_name, "arguments": arguments},
                                },
                            )
                            self.assertEqual(resp.status_code, 200)
                            return resp.json()["result"]

                    # Test desktop capture & window listing in mock mode
                    win_res = await _mcp_call("neko", "screen_capture", {"target": "desktop", "list_windows": True})
                    self.assertFalse(win_res["isError"])
                    self.assertIn("Mock PC Game Client", win_res["content"][0]["text"])

                    desk_res = await _mcp_call("neko", "screen_capture", {"target": "desktop", "send_to_qq": True})
                    self.assertFalse(desk_res["isError"])
                    neko_evs = await c_neko.poll_events("neko", timeout=1.0)
                    self.assertTrue(any(ev.get("kind") == "send_image" for ev in neko_evs))

                    # Dragon launches mock Arknights daily -> acquires device:mumu:0
                    daily_res = await _mcp_call("dragon", "arknights_run_daily", {})
                    self.assertFalse(daily_res["isError"])
                    daily_out = json.loads(daily_res["content"][0]["text"])
                    self.assertTrue(daily_out["started"])
                    self.assertEqual(daily_out["resource_locks"], ["device:mumu:0"])

                    # While dragon's daily runs on device:mumu:0, neko's screen_act is blocked by resource lock
                    tap_res = await _mcp_call("neko", "screen_act", {"action": "tap", "x": 500, "y": 500})
                    self.assertTrue(tap_res["isError"])
                    self.assertIn("device:mumu:0", tap_res["content"][0]["text"])

                    # Meanwhile neko CAN run mock PC game concurrently (desktop:foreground lock)
                    pc_res = await _mcp_call("neko", "mock_pc_run", {"hold_seconds": 5.0})
                    self.assertFalse(pc_res["isError"])

                    # Dragon receives ONLY dragon's task_finished event with bound QQ group context
                    dragon_evs = await c_dragon.poll_events("dragon", timeout=3.0)
                    finished = [ev for ev in dragon_evs if ev.get("kind") == "task_finished"]
                    self.assertEqual(len(finished), 1)
                    self.assertEqual(finished[0]["caller_id"], "dragon")
                    self.assertEqual(finished[0]["qq_group_openid"], "G_DRAGON")
                    self.assertEqual(finished[0]["room_id"], "main")
                    self.assertTrue(finished[0]["extra_lines"])

                    # Dragon calls /v1/tasks/stop -> stops neko's running PC task cross-caller!
                    st_before = await c_dragon.status()
                    self.assertEqual(len(st_before["active_tasks"]), 1)
                    stop_res = await c_dragon.stop_tasks(stop_all=True)
                    self.assertTrue(stop_res["stopped"])
                    self.assertEqual(stop_res["stopped_count"], 1)
                    st_after = await c_dragon.status()
                    self.assertEqual(st_after["active_tasks"], [])
                finally:
                    await c_dragon.close()
                    await c_neko.close()
            finally:
                await server.stop()
                await hub_svc.shutdown()

    async def test_config_mounting_across_agy_codex_dsh_and_bridge_reverse_wakeup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shared_shots = root / "shared_game_shots"
            shared_shots.mkdir(parents=True, exist_ok=True)

            # 1. Verify GameHubConfig YAML parsing & auto-mounted MCP across AGY / Codex / DSH
            cfg_file = root / "bot.yaml"
            cfg_file.write_text(
                f"""
arknights:
  enabled: false
acp_bridge:
  backend: agy
  mcp_port: 8765
runtime:
  data_dir: "{(root / 'bot_data').as_posix()}"
room:
  member_id: "neko"
game_hub:
  enabled: true
  url: "http://127.0.0.1:8780/mcp"
  token: "gh_tok_123"
  server_name: "games"
  screenshot_dir: "{shared_shots.as_posix()}"
""",
                encoding="utf-8",
            )
            loaded = load_config(cfg_file, dotenv_path=None)
            self.assertTrue(loaded.game_hub.enabled)
            self.assertEqual(loaded.effective_game_hub_caller_id(), "neko")
            eff = loaded.effective_external_mcp_servers()
            self.assertIn("games", eff)
            self.assertEqual(eff["games"].url, "http://127.0.0.1:8780/mcp")
            self.assertEqual(eff["games"].headers.get("X-MochiPaw-Caller"), "neko")

            # AGY plugin installer writes `games` + caller header + read_file permission for screenshot_dir
            fake_home = root / "home"
            info = install_agy_plugin(loaded, config_path=cfg_file, mode="http", home_dir=fake_home)
            mcp_servers = info["mcp_config"]["mcpServers"]
            self.assertIn("games", mcp_servers)
            self.assertEqual(mcp_servers["games"]["headers"]["X-MochiPaw-Caller"], "neko")
            self.assertEqual(mcp_servers["games"]["headers"]["Authorization"], "Bearer gh_tok_123")
            settings_data = json.loads((fake_home / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
            allow = settings_data["permissions"]["allow"]
            self.assertIn("mcp(mochipaw_games/*)", allow)
            self.assertIn("mcp(games/*)", allow)
            self.assertTrue(any(shared_shots.resolve().as_posix() in r for r in allow))

            # Codex command builder mounts `games` with caller header & bearer token env var
            codex_cmd = build_codex_app_server_command(["codex"], mcp_url="http://127.0.0.1:8766/mcp", external_mcp_servers=eff)
            codex_env = build_codex_subprocess_env(external_mcp_servers=eff)
            joined_cmd = " ".join(codex_cmd)
            self.assertIn('mcp_servers.games.url="http://127.0.0.1:8780/mcp"', joined_cmd)
            self.assertIn('mcp_servers.games.http_headers."X-MochiPaw-Caller"="neko"', joined_cmd)
            self.assertEqual(codex_env.get("MOCHIPAW_EXT_MCP_TOKEN_GAMES"), "gh_tok_123")

            # DSH provider mounts `games` with caller header & Authorization
            from mochipaw.bridge.acp_runner import AcpRunner

            dsh_runner = AcpRunner(loaded.acp_bridge, extra_external_mcp_servers=eff)
            dsh_mcps = DshProvider().build_acp_mcp_servers(dsh_runner)
            games_mcp = [m for m in dsh_mcps if m.get("name") == "games"]
            self.assertEqual(len(games_mcp), 1)
            hdr_map = {h["name"]: h["value"] for h in games_mcp[0]["headers"]}
            self.assertEqual(hdr_map.get("X-MochiPaw-Caller"), "neko")
            self.assertEqual(hdr_map.get("Authorization"), "Bearer gh_tok_123")

            # 2. End-to-end AcpQQBridgeService + live GameHubHTTPServer: meta sync, /status, /stop, reverse-wakeup
            gh_cfg = AppConfig(
                arknights=ArknightsConfig(
                    enabled=True,
                    mock_mode=True,
                    copilot_cache_dir=str(root / "gh_copilots"),
                    gamedata_dir=str(root / "gh_gamedata"),
                    plans_file=str(root / "gh_plans.json"),
                    depot_cache_file=str(root / "gh_depot.json"),
                ),
                runtime=RuntimeConfig(data_dir=str(root / "gh_data"), screenshot_dir=str(shared_shots)),
            )
            gh_service = GameHubService(gh_cfg, include_host_device=True)
            gh_service.registry.register_plugin(_MockPCGamePlugin(gh_service.task_manager))
            await gh_service.startup()
            gh_server = GameHubHTTPServer(gh_service, host="127.0.0.1", port=0, path="/mcp")
            await gh_server.start()
            try:
                bot_cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=False, mock_mode=True),
                    runtime=RuntimeConfig(data_dir=str(root / "bot2_data"), screenshot_dir=str(root / "bot2_shots")),
                    qq_official=QQOfficialConfig(app_id="1", client_secret="s", allowed_openids=["U_TEST"]),
                    acp_bridge=AcpBridgeConfig(
                        backend="agy",
                        workdir=str(root),
                        mcp_port=0,
                        prewarm_on_startup=False,
                        sessions_file=str(root / "bot2_data" / "sessions.json"),
                    ),
                    room=RoomConfig(member_id="dragon"),
                    game_hub=GameHubConfig(
                        enabled=True,
                        url=f"http://127.0.0.1:{gh_server.bound_port}/mcp",
                        caller_id="dragon",
                    ),
                )
                channel = _DummyChannel()
                bridge = AcpQQBridgeService(bot_cfg, channel=channel)
                woke_prompts: list[dict[str, Any]] = []

                async def _fake_exec_turn(**kwargs: Any) -> None:
                    woke_prompts.append(kwargs)

                bridge._execute_locked_agy_turn = _fake_exec_turn  # type: ignore[method-assign]
                await bridge.start()
                try:
                    # Meta synced automatically on startup
                    self.assertIn("MOCK_PC_GAME_RULE", bridge.acp.rules_text)
                    self.assertIn(shared_shots.resolve(), bridge._outbound_allowed_roots())

                    # /help includes remote plugin summaries & /status shows online GameHub
                    help_txt = await bridge._handle_quick_command(OfficialQQMessage(msg_id="h1", user_openid="U_TEST", text="/help"))
                    assert help_txt is not None
                    self.assertIn("托管 PC 原生游戏日常", help_txt)

                    st_txt = await bridge._handle_quick_command(OfficialQQMessage(msg_id="s1", user_openid="U_TEST", text="/status"))
                    assert st_txt is not None
                    self.assertIn("共享游戏执行器: 在线", st_txt)

                    # Bind caller context and trigger task on GameHub -> bridge receives event and reverse-wakes!
                    await bridge._sync_game_hub_context(session_key="U_TEST", openid="U_TEST")
                    async with httpx.AsyncClient(trust_env=False) as cli:
                        await cli.post(
                            f"http://127.0.0.1:{gh_server.bound_port}/mcp",
                            headers={"X-MochiPaw-Caller": "dragon"},
                            json={
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "tools/call",
                                "params": {"name": "mock_pc_run", "arguments": {"hold_seconds": 0.1}},
                            },
                        )
                    for _ in range(60):
                        if woke_prompts:
                            break
                        await asyncio.sleep(0.05)
                    self.assertEqual(len(woke_prompts), 1)
                    self.assertTrue(woke_prompts[0]["is_callback"])
                    self.assertIn("Mock PC 日常", woke_prompts[0]["prompt"])
                    self.assertEqual(woke_prompts[0]["user_openid"], "U_TEST")

                    # Start a long PC task and verify /stop cancels it on GameHub
                    async with httpx.AsyncClient(trust_env=False) as cli:
                        await cli.post(
                            f"http://127.0.0.1:{gh_server.bound_port}/mcp",
                            headers={"X-MochiPaw-Caller": "dragon"},
                            json={
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "tools/call",
                                "params": {"name": "mock_pc_run", "arguments": {"hold_seconds": 10.0}},
                            },
                        )
                    stop_txt = await bridge._handle_quick_command(OfficialQQMessage(msg_id="s2", user_openid="U_TEST", text="/stop"))
                    assert stop_txt is not None
                    self.assertIn("Mock PC 日常", stop_txt)
                    self.assertEqual(gh_service.task_manager.active_tasks(), [])
                finally:
                    await bridge.stop()
            finally:
                await gh_server.stop()
                await gh_service.shutdown()


if __name__ == "__main__":
    unittest.main()
