from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from autoarkknights.config import load_config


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


if __name__ == "__main__":
    unittest.main()
