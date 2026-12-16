from __future__ import annotations

import json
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

    def test_external_mcp_config_parsing_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_file = root / "config.yaml"
            cfg_file.write_text(
                """
acp_bridge:
  mcp_enabled: "false"
  mcp_servers:
    docs:
      url: "http://127.0.0.1:9000/mcp"
      bearer_token: "secret-docs-tok"
      headers:
        X-Custom: "yes"
    disabled_srv:
      enabled: false
  external_mcp_servers:
    fs:
      command: "npx"
      args: ["-y", "demo-fs"]
      env:
        MODE: "ro"
      cwd: "D:\\\\Work"
      startup_timeout_sec: 15
      tool_timeout_sec: 60
""",
                encoding="utf-8",
            )
            cfg = load_config(cfg_file, dotenv_path=None)
            self.assertFalse(cfg.acp_bridge.mcp_enabled)
            ext = cfg.acp_bridge.external_mcp_servers
            self.assertEqual(set(ext.keys()), {"docs", "disabled_srv", "fs"})
            self.assertEqual(ext["docs"].effective_transport(), "http")
            self.assertEqual(ext["docs"].bearer_token, "secret-docs-tok")
            self.assertEqual(ext["docs"].headers, {"X-Custom": "yes"})
            self.assertFalse(ext["disabled_srv"].enabled)
            self.assertEqual(ext["fs"].effective_transport(), "stdio")
            self.assertEqual(ext["fs"].args, ["-y", "demo-fs"])
            self.assertEqual(ext["fs"].env, {"MODE": "ro"})
            self.assertEqual(ext["fs"].startup_timeout_sec, 15)
            self.assertEqual(ext["fs"].tool_timeout_sec, 60)

            for bad_yaml in (
                'acp_bridge:\n  external_mcp_servers:\n    "bad.name":\n      url: "http://x"\n',
                'acp_bridge:\n  external_mcp_servers:\n    "MochiPaw":\n      url: "http://x"\n',
                'acp_bridge:\n  external_mcp_servers:\n    docs:\n      transport: "grpc"\n      url: "http://x"\n',
                'acp_bridge:\n  external_mcp_servers:\n    empty_srv: {}\n',
            ):
                bad_file = root / "bad.yaml"
                bad_file.write_text(bad_yaml, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_config(bad_file, dotenv_path=None)

    async def test_mcp_disabled_and_external_mcp_mounting_across_backends(self) -> None:
        from mochipaw.bridge.codex_app_server import (
            build_codex_app_server_command,
            build_codex_subprocess_env,
        )
        from mochipaw.bridge.providers import get_provider
        from mochipaw.config import ExternalMCPServerConfig

        ext_servers = {
            "docs": ExternalMCPServerConfig(
                url="http://127.0.0.1:9000/mcp",
                bearer_token="secret-docs-tok",
                headers={"X-Team": "alpha"},
            ),
            "fs": ExternalMCPServerConfig(
                command="npx",
                args=["-y", "demo-fs"],
                env={"ROOT": "/tmp"},
                cwd="/tmp",
            ),
            "off": ExternalMCPServerConfig(enabled=False, url="http://127.0.0.1:9999/mcp"),
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = AppConfig(
                arknights=ArknightsConfig(enabled=False),
                runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                qq_official=QQOfficialConfig(
                    inbound_media_dir=str(root / "in"),
                    outbound_media_dir=str(root / "out"),
                ),
                acp_bridge=AcpBridgeConfig(
                    backend="dsh",
                    mcp_enabled=False,
                    external_mcp_servers=ext_servers,
                    workdir=str(root),
                    prewarm_on_startup=False,
                    mcp_port=0,
                    sessions_file=str(root / "data" / "sessions.json"),
                ),
            )
            svc = AcpQQBridgeService(cfg, repo_dir=root)
            with mock.patch.object(svc.channel, "start_background"):
                await svc.start()
                try:
                    self.assertIsNone(svc.mcp_server._server)
                    self.assertEqual(svc.acp._mcp_url, "")
                    dsh_mcps = get_provider("dsh").build_acp_mcp_servers(svc.acp)  # type: ignore[attr-defined]
                    self.assertEqual([m["name"] for m in dsh_mcps], ["docs", "fs"])
                    self.assertEqual(
                        dsh_mcps[0]["headers"],
                        [{"name": "X-Team", "value": "alpha"}, {"name": "Authorization", "value": "Bearer secret-docs-tok"}],
                    )
                    self.assertEqual(dsh_mcps[1]["type"], "stdio")
                    self.assertEqual(dsh_mcps[1]["env"], [{"name": "ROOT", "value": "/tmp"}])
                    self.assertEqual(get_provider("agy").build_acp_mcp_servers(svc.acp), [])  # type: ignore[attr-defined]
                finally:
                    await svc.stop()

            c_env = build_codex_subprocess_env(proxy_url="none", external_mcp_servers=ext_servers, base_env={})
            self.assertEqual(c_env.get("MOCHIPAW_EXT_MCP_TOKEN_DOCS"), "secret-docs-tok")
            self.assertNotIn("MOCHIPAW_EXT_MCP_TOKEN_OFF", c_env)
            c_cmd = build_codex_app_server_command(["codex.exe"], external_mcp_servers=ext_servers)
            joined = " ".join(c_cmd)
            self.assertNotIn("secret-docs-tok", joined)
            self.assertNotIn("mcp_servers.mochipaw.", joined)
            self.assertNotIn("mcp_servers.off.", joined)
            self.assertNotIn("mcp_servers={}", joined)
            self.assertIn('mcp_servers.docs.url="http://127.0.0.1:9000/mcp"', c_cmd)
            self.assertIn('mcp_servers.docs.bearer_token_env_var="MOCHIPAW_EXT_MCP_TOKEN_DOCS"', c_cmd)
            self.assertIn('mcp_servers.fs.command="npx"', c_cmd)
            self.assertIn('mcp_servers.fs.cwd="/tmp"', c_cmd)

            home = root / "home"
            info = install_agy_plugin(cfg, config_path=root / "config.yaml", mode="http", home_dir=home)
            mcp_json = json.loads((Path(info["plugin_dir"]) / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(set(mcp_json["mcpServers"].keys()), {"docs", "fs"})
            self.assertEqual(mcp_json["mcpServers"]["docs"]["headers"]["Authorization"], "Bearer secret-docs-tok")
            self.assertEqual(mcp_json["mcpServers"]["fs"]["command"], "npx")
            settings = json.loads((home / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
            allow = settings["permissions"]["allow"]
            self.assertIn("mcp(docs/*)", allow)
            self.assertIn("mcp(mochipaw_docs/*)", allow)
            self.assertIn("mcp(fs/*)", allow)
            self.assertNotIn("mcp(mochipaw/*)", allow)


if __name__ == "__main__":
    unittest.main()
