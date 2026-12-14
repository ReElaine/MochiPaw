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
                'TEST_LLM_KEY="sk-demo-12345"\nTEST_OB_TOKEN=secret-token-xyz\n',
                encoding="utf-8",
            )
            cfg_file = root / "config.yaml"
            cfg_file.write_text(
                """
llm:
  base_url: "https://example.com/v1"
  api_key: "${TEST_LLM_KEY}"
  model: "gpt-4o-mini"
  max_tool_steps: 9
onebot:
  host: "127.0.0.1"
  port: 9091
  ws_path: "/ob/ws"
  access_token: "${TEST_OB_TOKEN}"
  allowed_users: ["10001", 10002]
  allowed_groups: [20001]
arknights:
  maa_dir: "D:\\\\MAA"
  mock_mode: true
runtime:
  data_dir: "%s"
  screenshot_dir: "%s"
"""
                % (str(root / "data").replace("\\", "\\\\"), str(root / "shots").replace("\\", "\\\\")),
                encoding="utf-8",
            )
            os.environ.pop("TEST_LLM_KEY", None)
            os.environ.pop("TEST_OB_TOKEN", None)
            try:
                cfg = load_config(cfg_file, dotenv_path=dotenv)
                cfg.ensure_directories()
            finally:
                os.environ.pop("TEST_LLM_KEY", None)
                os.environ.pop("TEST_OB_TOKEN", None)

            self.assertEqual(cfg.llm.api_key, "sk-demo-12345")
            self.assertEqual(cfg.llm.max_tool_steps, 9)
            self.assertEqual(cfg.onebot.access_token, "secret-token-xyz")
            self.assertEqual(cfg.onebot.allowed_users, [10001, 10002])
            self.assertEqual(cfg.onebot.allowed_groups, [20001])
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


if __name__ == "__main__":
    unittest.main()
