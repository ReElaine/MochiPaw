from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from mochipaw.bot.qq_official import OfficialQQMessage
from mochipaw.bridge.plugin_installer import install_agy_plugin
from mochipaw.bridge.service import AcpQQBridgeService
from mochipaw.config import (
    AcpBridgeConfig,
    AppConfig,
    ArknightsConfig,
    QQOfficialConfig,
    RuntimeConfig,
    load_config,
)
from mochipaw.core.plugin import MochiPlugin
from mochipaw.core.task_manager import TaskRecord, TaskStatus
from mochipaw.games.base import GamePlugin
from mochipaw.main import build_registry


class PluginsAndGenericMcpTests(unittest.IsolatedAsyncioTestCase):
    async def test_arknights_disabled_keeps_core_generic_and_skips_dirs(self) -> None:
        self.assertIs(GamePlugin, MochiPlugin)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            copilots = root / "copilots"
            gamedata = root / "gamedata"
            cfg = AppConfig(
                arknights=ArknightsConfig(
                    enabled=False,
                    mock_mode=False,
                    copilot_cache_dir=str(copilots),
                    gamedata_dir=str(gamedata),
                ),
                runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                qq_official=QQOfficialConfig(
                    allowed_openids=["U1"],
                    inbound_media_dir=str(root / "in"),
                    outbound_media_dir=str(root / "out"),
                ),
                acp_bridge=AcpBridgeConfig(
                    backend="codex",
                    workdir=str(root),
                    prewarm_on_startup=False,
                    mcp_port=0,
                    sessions_file=str(root / "data" / "acp_sessions.json"),
                ),
            )
            cfg.ensure_directories()
            self.assertFalse(copilots.exists())
            self.assertFalse(gamedata.exists())

            reg, _ = build_registry(cfg)
            self.assertEqual(reg.plugins, [])
            self.assertEqual(reg.list_tool_names(), [])

            svc = AcpQQBridgeService(cfg, repo_dir=root)
            try:
                self.assertIsNone(svc.ark_plugin)
                self.assertEqual(svc.acp.rules_text, "")
                with mock.patch("mochipaw.games.emulator.mumu.is_windows_process_running", return_value=True):
                    self.assertIsNone(svc._check_restart_blockers())

                help_text = await svc._handle_quick_command(
                    OfficialQQMessage(msg_id="m1", user_openid="U1", text="/help")
                )
                assert help_text is not None
                self.assertNotIn("PRTS", help_text)
                self.assertNotIn("抄作业", help_text)
                self.assertNotIn("MAA", help_text)

                captured_prompts: list[str] = []

                async def _fake_exec(**kwargs: Any) -> None:
                    captured_prompts.append(str(kwargs.get("prompt") or ""))

                rec = TaskRecord(
                    task_id="t1",
                    name="generic-job",
                    session_id="s1",
                    status=TaskStatus.SUCCEEDED,
                    result_summary="all done",
                    metadata={"qq_openid": "U1"},
                )
                with mock.patch.object(svc, "_execute_locked_agy_turn", side_effect=_fake_exec):
                    await svc._on_background_task_finished(rec, awaited_by_waiter=False)
                self.assertEqual(len(captured_prompts), 1)
                self.assertIn("all done", captured_prompts[0])
                self.assertNotIn("MaaCore", captured_prompts[0])
                self.assertNotIn("抄作业", captured_prompts[0])
            finally:
                await svc.stop()

            home = root / "home"
            info = install_agy_plugin(cfg, config_path=root / "config.yaml", mode="http", home_dir=home)
            rules = (Path(info["plugin_dir"]) / "rules" / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("通用操作守则", rules)
            self.assertNotIn("明日方舟", rules)
            self.assertNotIn("MaaCore", rules)

    async def test_dynamic_plugin_loader_and_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mod_name = f"_mochipaw_demo_plugin_{abs(hash(td)) % 1000000}"
            mod_file = root / f"{mod_name}.py"
            mod_file.write_text(
                "from pathlib import Path\n"
                "from mochipaw.core.plugin import MochiPlugin\n"
                "from mochipaw.core.registry import ToolSpec\n"
                "from mochipaw.core.types import ToolResult\n"
                "class DemoPlugin(MochiPlugin):\n"
                "    def __init__(self, config, task_manager):\n"
                "        self.config = config\n"
                "        self.task_manager = task_manager\n"
                "    @property\n"
                "    def name(self): return 'demo'\n"
                "    @property\n"
                "    def description(self): return 'Demo plugin'\n"
                "    def ensure_directories(self):\n"
                "        (Path(self.config.runtime.data_dir) / 'demo_dir').mkdir(parents=True, exist_ok=True)\n"
                "    def help_summary(self): return '运行演示插件工具'\n"
                "    def rules_text(self): return 'DEMO_PLUGIN_RULE_LINE'\n"
                "    def get_restart_blocker(self): return 'demo 正在忙'\n"
                "    def format_task_callback(self, record):\n"
                "        if record.metadata.get('demo'):\n"
                "            return (['- DemoTag: ok'], 'DEMO_CALLBACK_HINT')\n"
                "        return None\n"
                "    def check_environment(self): return ['DemoEnv: OK']\n"
                "    def register_tools(self, registry):\n"
                "        registry.register(ToolSpec('demo_ping', 'ping', {'type': 'object'}, lambda a, c: ToolResult({'pong': True})))\n",
                encoding="utf-8",
            )
            cfg_file = root / "config.yaml"
            cfg_file.write_text(
                f"""
runtime:
  data_dir: "{str(root / 'data').replace(chr(92), chr(92)*2)}"
  screenshot_dir: "{str(root / 'shots').replace(chr(92), chr(92)*2)}"
qq_official:
  allowed_openids: ["U1"]
  inbound_media_dir: "{str(root / 'in').replace(chr(92), chr(92)*2)}"
  outbound_media_dir: "{str(root / 'out').replace(chr(92), chr(92)*2)}"
acp_bridge:
  backend: "codex"
  workdir: "{str(root).replace(chr(92), chr(92)*2)}"
  prewarm_on_startup: false
  mcp_port: 0
  sessions_file: "{str(root / 'data' / 'sessions.json').replace(chr(92), chr(92)*2)}"
plugins:
  disabled: ["arknights"]
  modules: ["{mod_name}:DemoPlugin"]
""",
                encoding="utf-8",
            )
            sys.path.insert(0, str(root))
            try:
                cfg = load_config(cfg_file, dotenv_path=None)
                svc = AcpQQBridgeService(cfg, repo_dir=root)
                try:
                    self.assertIsNone(svc.ark_plugin)
                    self.assertIsNotNone(svc.registry.get_plugin("demo"))
                    self.assertTrue((root / "data" / "demo_dir").is_dir())
                    self.assertEqual(svc.registry.get_plugin("demo").check_environment(), ["DemoEnv: OK"])  # type: ignore[union-attr]
                    self.assertIn("demo_ping", svc.registry.list_tool_names())
                    self.assertEqual(svc.acp.rules_text, "DEMO_PLUGIN_RULE_LINE")
                    self.assertEqual(svc._check_restart_blockers(), "demo 正在忙")
                    help_text = await svc._handle_quick_command(
                        OfficialQQMessage(msg_id="m2", user_openid="U1", text="/help")
                    )
                    assert help_text is not None
                    self.assertIn("运行演示插件工具", help_text)

                    captured: list[str] = []

                    async def _fake_exec(**kwargs: Any) -> None:
                        captured.append(str(kwargs.get("prompt") or ""))

                    rec = TaskRecord(
                        task_id="t2",
                        name="demo-task",
                        session_id="s1",
                        status=TaskStatus.SUCCEEDED,
                        metadata={"qq_openid": "U1", "demo": True},
                    )
                    with mock.patch.object(svc, "_execute_locked_agy_turn", side_effect=_fake_exec):
                        await svc._on_background_task_finished(rec, awaited_by_waiter=False)
                    self.assertIn("- DemoTag: ok", captured[0])
                    self.assertIn("DEMO_CALLBACK_HINT", captured[0])
                finally:
                    await svc.stop()

                cfg.plugins.disabled.append("demo")
                reg_dis, _ = build_registry(cfg)
                self.assertEqual(reg_dis.plugins, [])

                cfg.plugins.modules = ["invalid_spec_no_colon"]
                with self.assertRaises(ValueError):
                    build_registry(cfg)
            finally:
                sys.path.remove(str(root))
                sys.modules.pop(mod_name, None)


if __name__ == "__main__":
    unittest.main()
