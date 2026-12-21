from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from mochipaw.config import AcpBridgeConfig, AgyBridgeConfig, AppConfig, load_config


class ConfigTests(unittest.TestCase):
    def test_load_example_config_with_env_expansion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dotenv = root / ".env"
            dotenv.write_text(
                'TEST_QQ_APP_ID="102030405"\nTEST_QQ_SECRET=secret-qq-xyz\n',
                encoding="utf-8",
            )
            cfg_file = root / "config.yaml"
            cfg_file.write_text(
                """
llm:
  base_url: "https://example.com/v1"
  vision_max_width: 960
  vision_jpeg_quality: 82
onebot:
  host: "127.0.0.1"
  port: 9091
qq_official:
  app_id: "${TEST_QQ_APP_ID}"
  client_secret: "${TEST_QQ_SECRET}"
  sandbox: true
  allowed_openids: ["USER_OPENID_1"]
arknights:
  maa_dir: "D:\\\\MAA"
  mock_mode: true
  copilot_cache_dir: "%s"
  maa_update_dir: "%s"
  gamedata_dir: "%s"
runtime:
  data_dir: "%s"
  screenshot_dir: "%s"
"""
                % (
                    str(root / "services" / "arknights" / "copilots").replace("\\", "\\\\"),
                    str(root / "services" / "arknights" / "maa_updates").replace("\\", "\\\\"),
                    str(root / "services" / "arknights" / "arknights_gamedata").replace("\\", "\\\\"),
                    str(root / "data").replace("\\", "\\\\"),
                    str(root / "shots").replace("\\", "\\\\"),
                ),
                encoding="utf-8",
            )
            os.environ.pop("TEST_QQ_APP_ID", None)
            os.environ.pop("TEST_QQ_SECRET", None)
            try:
                cfg = load_config(cfg_file, dotenv_path=dotenv)
                cfg.ensure_directories()
            finally:
                os.environ.pop("TEST_QQ_APP_ID", None)
                os.environ.pop("TEST_QQ_SECRET", None)

            self.assertEqual(cfg.qq_official.app_id, "102030405")
            self.assertEqual(cfg.qq_official.client_secret, "secret-qq-xyz")
            self.assertTrue(cfg.qq_official.sandbox)
            self.assertEqual(cfg.qq_official.allowed_openids, ["USER_OPENID_1"])
            self.assertEqual(cfg.runtime.vision_max_width, 960)
            self.assertEqual(cfg.runtime.vision_jpeg_quality, 82)
            self.assertTrue(cfg.arknights.mock_mode)
            self.assertTrue((root / "data").is_dir())
            self.assertTrue((root / "shots").is_dir())

    def test_load_acp_bridge_and_legacy_agy_bridge_compat(self) -> None:
        self.assertIs(AgyBridgeConfig, AcpBridgeConfig)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dsh = root / "config_dsh.yaml"
            cfg_dsh.write_text(
                """
acp_bridge:
  backend: "DSH"
  dsh_bin: "dsh"
  dsh_profile: "acp"
  dsh_patch: "custom_patch.yml"
  personas:
    deepseek: "personas/gemini.md"
""",
                encoding="utf-8",
            )
            loaded = load_config(cfg_dsh, dotenv_path=None)
            self.assertEqual(loaded.acp_bridge.backend, "dsh")
            self.assertEqual(loaded.agy_bridge.backend, "dsh")
            self.assertEqual(loaded.acp_bridge.dsh_profile, "acp")
            self.assertEqual(loaded.acp_bridge.dsh_patch, "custom_patch.yml")
            self.assertEqual(loaded.acp_bridge.personas, {"deepseek": "personas/gemini.md"})

            # Legacy agy_bridge section continues loading seamlessly
            cfg_legacy = root / "config_legacy.yaml"
            cfg_legacy.write_text(
                """
agy_bridge:
  model: "gemini-4-neon-high"
  mcp_port: 8799
""",
                encoding="utf-8",
            )
            loaded_legacy = load_config(cfg_legacy, dotenv_path=None)
            self.assertEqual(loaded_legacy.acp_bridge.backend, "agy")
            self.assertEqual(loaded_legacy.acp_bridge.model, "gemini-4-neon-high")
            self.assertEqual(loaded_legacy.acp_bridge.mcp_port, 8799)

            # Codex backend and sandbox config
            cfg_codex = root / "config_codex.yaml"
            cfg_codex.write_text(
                """
acp_bridge:
  backend: "codex"
  codex_bin: "codex"
  codex_sandbox: "workspace-write"
  codex_approval_policy: "never"
  personas:
    codex: "personas/gemini.md"
""",
                encoding="utf-8",
            )
            loaded_codex = load_config(cfg_codex, dotenv_path=None)
            self.assertEqual(loaded_codex.acp_bridge.backend, "codex")
            self.assertEqual(loaded_codex.acp_bridge.codex_bin, "codex")
            self.assertEqual(loaded_codex.acp_bridge.codex_sandbox, "workspace-write")
            self.assertEqual(loaded_codex.acp_bridge.codex_approval_policy, "never")
            self.assertEqual(loaded_codex.acp_bridge.personas, {"codex": "personas/gemini.md"})

            cfg_bad_sandbox = root / "config_bad_sandbox.yaml"
            cfg_bad_sandbox.write_text("acp_bridge:\n  codex_sandbox: invalid-box\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(cfg_bad_sandbox, dotenv_path=None)

            # Invalid backend raises clearly
            cfg_bad = root / "config_bad.yaml"
            cfg_bad.write_text("acp_bridge:\n  backend: unknown_agent\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(cfg_bad, dotenv_path=None)

            # AppConfig supports legacy agy_bridge= kwarg
            custom = AcpBridgeConfig(backend="dsh")
            app = AppConfig(agy_bridge=custom)
            self.assertIs(app.acp_bridge, custom)
            self.assertIs(app.agy_bridge, custom)

    def test_load_auto_compact_and_timeout_config(self) -> None:
        defaults = AcpBridgeConfig()
        self.assertEqual(defaults.turn_max_wall_seconds, 1800)
        self.assertTrue(defaults.auto_compact_enabled)
        self.assertEqual(defaults.auto_compact_threshold_tokens, 260000)
        self.assertAlmostEqual(defaults.auto_compact_threshold_ratio, 0.55)
        self.assertEqual(defaults.auto_compact_idle_delay_seconds, 75)
        self.assertEqual(defaults.auto_compact_cooldown_seconds, 600)
        self.assertTrue(defaults.auto_compact_notify)
        self.assertTrue(defaults.agy_plugin_sync)

        with tempfile.TemporaryDirectory() as td:
            cfg_file = Path(td) / "config_ac.yaml"
            cfg_file.write_text(
                """
acp_bridge:
  turn_timeout_seconds: 420
  turn_max_wall_seconds: 900
  auto_compact_enabled: false
  auto_compact_threshold_tokens: 180000
  auto_compact_threshold_ratio: 0.4
  auto_compact_idle_delay_seconds: 45
  auto_compact_cooldown_seconds: 300
  auto_compact_notify: false
  agy_plugin_sync: "false"
""",
                encoding="utf-8",
            )
            loaded = load_config(cfg_file, dotenv_path=None)
            self.assertEqual(loaded.acp_bridge.turn_timeout_seconds, 420)
            self.assertEqual(loaded.acp_bridge.turn_max_wall_seconds, 900)
            self.assertFalse(loaded.acp_bridge.auto_compact_enabled)
            self.assertEqual(loaded.acp_bridge.auto_compact_threshold_tokens, 180000)
            self.assertAlmostEqual(loaded.acp_bridge.auto_compact_threshold_ratio, 0.4)
            self.assertEqual(loaded.acp_bridge.auto_compact_idle_delay_seconds, 45)
            self.assertEqual(loaded.acp_bridge.auto_compact_cooldown_seconds, 300)
            self.assertFalse(loaded.acp_bridge.auto_compact_notify)
            self.assertFalse(loaded.acp_bridge.agy_plugin_sync)

    def test_arknights_service_data_paths_and_maa_update_dir(self) -> None:
        from mochipaw.config import ArknightsConfig, QQOfficialConfig, RuntimeConfig
        from mochipaw.core.task_manager import TaskManager
        from mochipaw.games.arknights.plugin import ArknightsPlugin

        defaults = ArknightsConfig()
        self.assertEqual(defaults.copilot_cache_dir, r"data\services\arknights\copilots")
        self.assertEqual(defaults.maa_update_dir, r"data\services\arknights\maa_updates")
        self.assertEqual(defaults.gamedata_dir, r"data\services\arknights\arknights_gamedata")
        self.assertEqual(defaults.plans_file, r"data\services\arknights\arknights_plans.json")
        self.assertEqual(defaults.depot_cache_file, r"data\services\arknights\depot_cache.json")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            svc_root = root / "services" / "arknights"
            agy_data = root / "agy"
            cfg = AppConfig(
                arknights=ArknightsConfig(
                    enabled=True,
                    mock_mode=True,
                    copilot_cache_dir=str(svc_root / "copilots"),
                    maa_update_dir=str(svc_root / "maa_updates"),
                    gamedata_dir=str(svc_root / "arknights_gamedata"),
                    plans_file=str(svc_root / "arknights_plans.json"),
                    depot_cache_file=str(svc_root / "depot_cache.json"),
                ),
                runtime=RuntimeConfig(
                    data_dir=str(agy_data),
                    screenshot_dir=str(agy_data / "screenshots"),
                ),
                qq_official=QQOfficialConfig(
                    inbound_media_dir=str(agy_data / "qq_inbound"),
                    outbound_media_dir=str(agy_data / "qq_outbox"),
                ),
            )
            cfg.ensure_directories()
            plugin = ArknightsPlugin(cfg, TaskManager())
            self.assertEqual(plugin.maa_updater.update_cache_dir, svc_root / "maa_updates")
            self.assertTrue((svc_root / "maa_updates").is_dir())
            self.assertFalse((agy_data / "maa_updates").exists())

            # Empty maa_update_dir gracefully falls back to runtime.data_dir / maa_updates
            cfg_fallback = AppConfig(
                arknights=ArknightsConfig(
                    enabled=True,
                    mock_mode=True,
                    copilot_cache_dir=str(svc_root / "copilots"),
                    maa_update_dir="",
                    gamedata_dir=str(svc_root / "arknights_gamedata"),
                ),
                runtime=RuntimeConfig(
                    data_dir=str(agy_data),
                    screenshot_dir=str(agy_data / "screenshots"),
                ),
            )
            plugin_fb = ArknightsPlugin(cfg_fallback, TaskManager())
            self.assertEqual(plugin_fb.maa_updater.update_cache_dir, agy_data / "maa_updates")

            # Disabled Arknights skips maa_update_dir creation
            disabled_dir = root / "should_not_exist" / "maa_updates"
            cfg_disabled = AppConfig(
                arknights=ArknightsConfig(
                    enabled=False,
                    copilot_cache_dir=str(root / "should_not_exist" / "copilots"),
                    maa_update_dir=str(disabled_dir),
                    gamedata_dir=str(root / "should_not_exist" / "gamedata"),
                ),
                runtime=RuntimeConfig(
                    data_dir=str(agy_data),
                    screenshot_dir=str(agy_data / "screenshots"),
                ),
                qq_official=QQOfficialConfig(
                    inbound_media_dir=str(agy_data / "qq_inbound"),
                    outbound_media_dir=str(agy_data / "qq_outbox"),
                ),
            )
            cfg_disabled.ensure_directories()
            self.assertFalse(disabled_dir.exists())


if __name__ == "__main__":
    unittest.main()
