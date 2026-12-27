from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from mochipaw.bot.qq_official import OfficialQQMessage
from mochipaw.bridge.acp_runner import (
    AcpRunner,
    parse_acp_config_options,
    resolve_dsh_command,
)
from mochipaw.bridge.jsonrpc_stdio import JsonRpcStdioProcess
from mochipaw.bridge.lifecycle import GitUpdateResult, run_git_pull_ff_only, sync_dependencies_if_needed
from mochipaw.bridge.plugin_installer import install_agy_plugin
from mochipaw.bridge.process_utils import (
    build_subprocess_env,
    parse_windows_proxy_server,
    run_subprocess_capture,
)
from mochipaw.bridge.service import AgyQQBridgeService
from mochipaw.config import AcpBridgeConfig, AgyBridgeConfig, AppConfig, ArknightsConfig, QQOfficialConfig, RuntimeConfig
from mochipaw.core.task_manager import TaskRecord
from mochipaw.core.types import SessionContext
from tests.qq_bridge_fixtures import MOCK_ACP_BASIC_SCRIPT, _MockQQPlatform


class BridgeLifecycleAndUtilsTests(unittest.IsolatedAsyncioTestCase):
    async def test_windows_proxy_parsing_and_env_builder(self) -> None:
        self.assertEqual(
            parse_windows_proxy_server("127.0.0.1:7897"),
            ("http://127.0.0.1:7897", "http://127.0.0.1:7897"),
        )
        self.assertEqual(
            parse_windows_proxy_server("http=127.0.0.1:7890;https=127.0.0.1:7891"),
            ("http://127.0.0.1:7890", "http://127.0.0.1:7891"),
        )
        self.assertEqual(
            parse_windows_proxy_server("socks=127.0.0.1:7897"),
            ("socks5://127.0.0.1:7897", "socks5://127.0.0.1:7897"),
        )

        env = build_subprocess_env(proxy_url="127.0.0.1:7897", base_env={"PATH": "C:\\Windows"})
        self.assertEqual(env["HTTP_PROXY"], "http://127.0.0.1:7897")
        self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:7897")
        self.assertIn("127.0.0.1", env["NO_PROXY"])
        self.assertIn("localhost", env["NO_PROXY"])

        env_none = build_subprocess_env(proxy_url="none", base_env={"PATH": "C:\\Windows"})
        self.assertNotIn("HTTPS_PROXY", env_none)
        self.assertIn("127.0.0.1", env_none["NO_PROXY"])

    async def test_run_subprocess_capture_success_and_timeout(self) -> None:
        rc, out, err = await run_subprocess_capture(
            [sys.executable, "-c", "import sys; print('ok_out'); print('ok_err', file=sys.stderr)"],
            timeout=5.0,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, "ok_out")
        self.assertEqual(err, "ok_err")

        rc_to, _, err_to = await run_subprocess_capture(
            [sys.executable, "-c", "import time; time.sleep(5.0)"],
            timeout=0.2,
        )
        self.assertEqual(rc_to, 124)
        self.assertIn("命令执行超时", err_to)

    async def test_jsonrpc_stdio_wire_format_flags(self) -> None:
        class _ProbeJsonRpc(JsonRpcStdioProcess):
            def __init__(self, proc: asyncio.subprocess.Process, *, include_version: bool) -> None:
                self._include_jsonrpc_version = include_version
                self.lines_seen: list[dict[str, Any]] = []
                super().__init__(proc, backend="probe")

            async def _read_stdout(self) -> None:
                assert self.proc.stdout is not None
                while True:
                    raw = await self.proc.stdout.readline()
                    if not raw:
                        break
                    obj = json.loads(raw.decode("utf-8"))
                    self.lines_seen.append(obj)
                    if "id" in obj:
                        fut = self._pending_rpc.get(obj["id"])
                        if fut is not None and not fut.done():
                            fut.set_result({"echo": obj})

        echo_code = "import sys\nfor line in sys.stdin:\n    sys.stdout.write(line)\n    sys.stdout.flush()\n"
        for include_ver in (True, False):
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-u",
                "-c",
                echo_code,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            client = _ProbeJsonRpc(proc, include_version=include_ver)
            try:
                await client.notify("ping/note")
                resp = await client.rpc("test/call", {"k": 1}, timeout=5.0)
                echo_rpc = resp["echo"]
                if include_ver:
                    self.assertEqual(echo_rpc.get("jsonrpc"), "2.0")
                    self.assertEqual(client.lines_seen[0].get("jsonrpc"), "2.0")
                else:
                    self.assertNotIn("jsonrpc", echo_rpc)
                    self.assertNotIn("jsonrpc", client.lines_seen[0])
                    self.assertNotIn("params", client.lines_seen[0])
            finally:
                await client.close_gracefully(wait_timeout=2.0)

    async def test_plugin_installer_http_and_cli_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            cli_dir = home / ".gemini" / "antigravity-cli"
            cli_dir.mkdir(parents=True)
            (cli_dir / "settings.json").write_text(
                json.dumps({"theme": "dark", "permissions": {"allow": ["command(git status)"]}}),
                encoding="utf-8",
            )

            cfg = AppConfig(
                runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "data" / "screenshots")),
                agy_bridge=AgyBridgeConfig(mcp_host="127.0.0.1", mcp_port=8799, mcp_path="/mcp"),
            )
            info = install_agy_plugin(cfg, config_path=root / "config.yaml", mode="http", home_dir=home)
            pdir = Path(info["plugin_dir"])
            self.assertTrue((pdir / "plugin.json").is_file())
            self.assertTrue((pdir / "rules" / "AGENTS.md").is_file())
            self.assertTrue((pdir / "skills" / "arknights-automation" / "SKILL.md").is_file())

            mcp_json = json.loads((pdir / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(mcp_json["mcpServers"]["mochipaw"]["url"], "http://127.0.0.1:8799/mcp")

            settings = json.loads((cli_dir / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(settings["theme"], "dark")
            self.assertIn("command(git status)", settings["permissions"]["allow"])
            self.assertIn("mcp(mochipaw_mochipaw/*)", settings["permissions"]["allow"])
            self.assertIn("mcp(mochipaw/*)", settings["permissions"]["allow"])
            info2 = install_agy_plugin(cfg, config_path=root / "config.yaml", mode="http", home_dir=home)
            self.assertEqual(info2["added_permissions"], [])

    async def test_restart_and_update_commands_permissions_busy_guard_and_ready_notice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mock_script = root / "mock_acp_basic.py"
            mock_script.write_text(MOCK_ACP_BASIC_SCRIPT, encoding="utf-8")

            platform = _MockQQPlatform()
            await platform.start()
            try:
                cfg_open = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(root / "data_open"), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=[],
                        inbound_media_dir=str(root / "inbound"),
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                        streaming_enabled=False,
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="acp",
                        workdir=str(root),
                        prewarm_on_startup=False,
                        mcp_port=0,
                        sessions_file=str(root / "data_open" / "agy_sessions.json"),
                    ),
                )
                svc_open = AgyQQBridgeService(cfg_open, agy_command_override=[sys.executable, str(mock_script)], repo_dir=root)
                await svc_open.start()
                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                    await platform.push_c2c_event("m_deny_1", "OPENID_ADMIN", "/restart", seq=1)
                    for _ in range(40):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("白名单", platform.sent_messages[0]["payload"]["content"])
                    self.assertIn("OPENID_ADMIN", platform.sent_messages[0]["payload"]["content"])
                    self.assertFalse(svc_open.restart_requested)
                finally:
                    await svc_open.stop()

                platform.sent_messages.clear()
                platform.ws_ready.clear()

                pull_state = {"mode": "uptodate"}
                plugin_synced_count = {"n": 0}
                deps_called = {"n": 0}

                async def _fake_pull(_repo: Path) -> GitUpdateResult:
                    if pull_state["mode"] == "uptodate":
                        return GitUpdateResult(ok=True, updated=False, old_commit="aaaa111", new_commit="aaaa111", new_oneline="aaaa111 same")
                    return GitUpdateResult(
                        ok=True,
                        updated=True,
                        old_commit="aaaa111",
                        new_commit="bbbb222",
                        new_oneline="bbbb222 add cool feature",
                        changed_files=["pyproject.toml", "src/mochipaw/main.py"],
                        commits_summary="bbbb222 add cool feature",
                        deps_changed=True,
                    )

                def _fake_plugin_sync() -> dict[str, Any]:
                    plugin_synced_count["n"] += 1
                    return {"plugin_dir": str(root)}

                async def _fake_deps(_repo: Path) -> tuple[bool, str]:
                    deps_called["n"] += 1
                    return True, "依赖清单已同步"

                data_dir = root / "data_admin"
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(data_dir), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=["OPENID_ADMIN"],
                        inbound_media_dir=str(root / "inbound"),
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                        streaming_enabled=False,
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="acp",
                        workdir=str(root),
                        prewarm_on_startup=False,
                        mcp_port=0,
                        sessions_file=str(data_dir / "agy_sessions.json"),
                    ),
                )
                svc = AgyQQBridgeService(
                    cfg,
                    agy_command_override=[sys.executable, str(mock_script)],
                    repo_dir=root,
                    git_pull_override=_fake_pull,
                    plugin_sync_override=_fake_plugin_sync,
                    deps_sync_override=_fake_deps,
                )
                await svc.start()
                await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                try:
                    gate = asyncio.Event()

                    async def _busy_job(_rec: TaskRecord, ev: asyncio.Event) -> str:
                        t1 = asyncio.create_task(gate.wait())
                        t2 = asyncio.create_task(ev.wait())
                        _, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                        for p in pending:
                            p.cancel()
                            try:
                                await p
                            except asyncio.CancelledError:
                                pass
                        return "done"

                    svc.task_manager.start_background_task("测试挂机中", _busy_job, SessionContext(session_id="s"))
                    await platform.push_c2c_event("m_busy_1", "OPENID_ADMIN", "/restart", seq=2)
                    for _ in range(40):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("/restart force", platform.sent_messages[0]["payload"]["content"])
                    self.assertFalse(svc.restart_requested)

                    await svc.task_manager.cancel_task()
                    svc._startup_commit = "aaaa111"
                    before_upd_idx = len(platform.sent_messages)

                    await platform.push_c2c_event("m_upd_same", "OPENID_ADMIN", "/update", seq=3)
                    for _ in range(40):
                        if len(platform.sent_messages) >= before_upd_idx + 1:
                            break
                        await asyncio.sleep(0.05)
                    same_txt = (
                        platform.sent_messages[before_upd_idx]["payload"].get("content")
                        or (platform.sent_messages[before_upd_idx]["payload"].get("markdown") or {}).get("content", "")
                    )
                    self.assertIn("当前已是最新版本", same_txt)
                    self.assertFalse(svc.restart_requested)

                    before_new_idx = len(platform.sent_messages)
                    pull_state["mode"] = "new"
                    await platform.push_c2c_event("m_upd_new", "OPENID_ADMIN", "/update", seq=4)
                    await asyncio.wait_for(svc.wait_until_stopped(), timeout=5.0)
                    self.assertTrue(svc.restart_requested)
                    self.assertEqual(plugin_synced_count["n"], 1)
                    self.assertEqual(deps_called["n"], 1)
                    new_txts = [
                        (m["payload"].get("content") or (m["payload"].get("markdown") or {}).get("content", ""))
                        for m in platform.sent_messages[before_new_idx:]
                    ]
                    self.assertTrue(any("aaaa111 → bbbb222" in t for t in new_txts), f"Unexpected messages: {new_txts}")

                    dup_reply = await svc._handle_quick_command(
                        OfficialQQMessage(msg_id="m_dup", user_openid="OPENID_ADMIN", text="/restart")
                    )
                    self.assertIn("正在重启", dup_reply or "")
                finally:
                    await svc.stop()

                platform.sent_messages.clear()
                platform.ws_ready.clear()
                svc2 = AgyQQBridgeService(
                    cfg,
                    agy_command_override=[sys.executable, str(mock_script)],
                    repo_dir=Path(__file__).resolve().parents[1],
                    plugin_sync_override=_fake_plugin_sync,
                )
                await svc2.start()
                try:
                    for _ in range(60):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertEqual(len(platform.sent_messages), 1)
                    ready_txt = platform.sent_messages[0]["payload"]["content"]
                    self.assertIn("已重启就绪", ready_txt)
                    self.assertIn("/update", ready_txt)
                    self.assertIn("依赖清单已同步", ready_txt)
                    self.assertFalse((data_dir / "restart_notice.json").exists())
                finally:
                    await svc2.stop()
            finally:
                await platform.stop()

    async def test_git_pull_ff_only_aborts_on_dirty_repo_and_pulls_clean_ff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare = root / "remote.git"
            work_a = root / "work_a"
            work_b = root / "work_b"

            def _git(cwd: Path, *args: str) -> None:
                subprocess.run(
                    ["git", *args],
                    cwd=str(cwd),
                    check=True,
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                )

            bare.mkdir()
            _git(bare, "init", "--bare")
            _git(root, "clone", str(bare), str(work_a))
            _git(work_a, "config", "user.email", "test@example.com")
            _git(work_a, "config", "user.name", "Tester")
            (work_a / "hello.txt").write_text("v1\n", encoding="utf-8")
            (work_a / "pyproject.toml").write_text(
                '[project]\nname = "demo"\nversion = "0.1.0"\ndescription = "init"\ndependencies = ["httpx>=0.27.0"]\n',
                encoding="utf-8",
            )
            _git(work_a, "add", ".")
            _git(work_a, "commit", "-m", "init v1")
            _git(work_a, "push", "-u", "origin", "HEAD")

            _git(root, "clone", str(bare), str(work_b))
            _git(work_b, "config", "user.email", "test@example.com")
            _git(work_b, "config", "user.name", "Tester")

            r_same = await run_git_pull_ff_only(work_b, proxy_url="none")
            self.assertTrue(r_same.ok)
            self.assertFalse(r_same.updated)

            (work_a / "pyproject.toml").write_text(
                '[project]\nname = "demo"\nversion = "0.2.0"\ndescription = "updated"\ndependencies = ["httpx>=0.27.0"]\n',
                encoding="utf-8",
            )
            _git(work_a, "add", "pyproject.toml")
            _git(work_a, "commit", "-m", "bump version to 0.2.0")
            _git(work_a, "push")

            (work_b / "hello.txt").write_text("local dirty edit\n", encoding="utf-8")
            r_dirty = await run_git_pull_ff_only(work_b, proxy_url="none")
            self.assertFalse(r_dirty.ok)
            self.assertIn("未提交改动", r_dirty.error_output)
            self.assertEqual((work_b / "hello.txt").read_text(encoding="utf-8"), "local dirty edit\n")

            _git(work_b, "checkout", "--", "hello.txt")
            r_ff = await run_git_pull_ff_only(work_b, proxy_url="none")
            self.assertTrue(r_ff.ok)
            self.assertTrue(r_ff.updated)
            self.assertFalse(r_ff.deps_changed)
            self.assertIn("bump version to 0.2.0", r_ff.commits_summary)
            self.assertIn('version = "0.2.0"', (work_b / "pyproject.toml").read_text(encoding="utf-8"))

            (work_a / "pyproject.toml").write_text(
                '[project]\nname = "demo"\nversion = "0.2.0"\ndescription = "updated"\ndependencies = ["httpx>=0.27.0", "PyYAML>=6.0"]\n',
                encoding="utf-8",
            )
            _git(work_a, "add", "pyproject.toml")
            _git(work_a, "commit", "-m", "add PyYAML dependency")
            _git(work_a, "push")

            r_dep = await run_git_pull_ff_only(work_b, proxy_url="none")
            self.assertTrue(r_dep.ok)
            self.assertTrue(r_dep.updated)
            self.assertTrue(r_dep.deps_changed)

    async def test_sync_dependencies_prefers_uv_pip_and_falls_back_to_python_pip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pyproject.toml").write_text(
                '[project]\nname = "demo"\nversion = "0.1.0"\ndependencies = ["httpx>=0.27.0", "PyYAML>=6.0"]\n',
                encoding="utf-8",
            )

            seen_cmds: list[list[str]] = []

            async def _fake_uv_ok(cmd: list[str], **_kwargs: Any) -> tuple[int, str, str]:
                seen_cmds.append(list(cmd))
                return 0, "installed", ""

            with (
                mock.patch("mochipaw.bridge.lifecycle.shutil.which", return_value="C:\\Tools\\uv.exe"),
                mock.patch("mochipaw.bridge.lifecycle.run_subprocess_capture", side_effect=_fake_uv_ok),
            ):
                ok, note = await sync_dependencies_if_needed(root, proxy_url="none")
            self.assertTrue(ok)
            self.assertIn("uv pip", note)
            self.assertEqual(len(seen_cmds), 1)
            self.assertEqual(seen_cmds[0][:5], ["C:\\Tools\\uv.exe", "pip", "install", "--python", sys.executable])
            self.assertNotIn("sync", seen_cmds[0])
            if os.name == "nt":
                self.assertIn("--link-mode=copy", seen_cmds[0])
            self.assertIn("httpx>=0.27.0", seen_cmds[0])
            self.assertIn("PyYAML>=6.0", seen_cmds[0])

            seen_cmds.clear()

            async def _fake_uv_fail_pip_ok(cmd: list[str], **_kwargs: Any) -> tuple[int, str, str]:
                seen_cmds.append(list(cmd))
                if cmd[0].endswith("uv.exe"):
                    return 1, "", "uv lock failed"
                return 0, "pip ok", ""

            with (
                mock.patch("mochipaw.bridge.lifecycle.shutil.which", return_value="C:\\Tools\\uv.exe"),
                mock.patch("mochipaw.bridge.lifecycle.run_subprocess_capture", side_effect=_fake_uv_fail_pip_ok),
            ):
                ok2, note2 = await sync_dependencies_if_needed(root, proxy_url="none")
            self.assertTrue(ok2)
            self.assertIn("pip", note2)
            self.assertEqual(len(seen_cmds), 2)
            self.assertEqual(seen_cmds[1][:4], [sys.executable, "-m", "pip", "install"])
            self.assertIn("httpx>=0.27.0", seen_cmds[1])

            async def _fake_all_fail(cmd: list[str], **_kwargs: Any) -> tuple[int, str, str]:
                return 1, "", f"failed: {cmd[0]}"

            with (
                mock.patch("mochipaw.bridge.lifecycle.shutil.which", return_value="C:\\Tools\\uv.exe"),
                mock.patch("mochipaw.bridge.lifecycle.run_subprocess_capture", side_effect=_fake_all_fail),
            ):
                ok3, note3 = await sync_dependencies_if_needed(root, proxy_url="none")
            self.assertFalse(ok3)
            self.assertIn("failed:", note3)

    def test_resolve_dsh_command_and_parse_acp_config_options(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw_opts = [
                {
                    "id": "model",
                    "name": "Model",
                    "category": "model",
                    "type": "select",
                    "currentValue": '["deepseek-official","deepseek-v4-flash"]',
                    "options": [
                        {
                            "group": "deepseek-official",
                            "name": "DeepSeek",
                            "options": [
                                {"value": '["deepseek-official","deepseek-v4-flash"]', "name": "deepseek-v4-flash"},
                                {"value": '["deepseek-official","deepseek-v4-pro"]', "name": "DeepSeek-V4-Pro"},
                            ],
                        },
                        {
                            "group": "deepseek-account",
                            "name": "DeepSeek Account",
                            "options": [
                                {"value": '["deepseek-account","deepseek-v4-pro"]', "name": "DeepSeek-V4-Pro"},
                            ],
                        },
                    ],
                },
                {
                    "id": "reasoning_effort",
                    "name": "Reasoning effort",
                    "category": "thought_level",
                    "type": "select",
                    "currentValue": "high",
                    "options": [
                        {"value": "off", "name": "Off"},
                        {"value": "low", "name": "Low"},
                        {"value": "high", "name": "High"},
                        {"value": "max", "name": "Max"},
                    ],
                },
            ]
            parsed = parse_acp_config_options(raw_opts)
            self.assertEqual(parsed["model_config_id"], "model")
            self.assertEqual(parsed["current_model"], '["deepseek-official","deepseek-v4-flash"]')
            self.assertEqual(len(parsed["models"]), 3)
            self.assertIn(('["deepseek-official","deepseek-v4-pro"]', "DeepSeek-V4-Pro (DeepSeek)"), parsed["models"])
            self.assertIn(('["deepseek-account","deepseek-v4-pro"]', "DeepSeek-V4-Pro (DeepSeek Account)"), parsed["models"])
            self.assertEqual(parsed["effort_config_id"], "reasoning_effort")
            self.assertEqual(parsed["current_effort"], "high")
            self.assertEqual([e[0] for e in parsed["efforts"]], ["off", "low", "high", "max"])

            if sys.platform.startswith("win"):
                npm_dir = root / "npm"
                bin_js = npm_dir / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js"
                bin_js.parent.mkdir(parents=True)
                bin_js.write_text("// stub", encoding="utf-8")
                node_exe = npm_dir / "node.exe"
                node_exe.write_text("stub", encoding="utf-8")
                dsh_cmd = npm_dir / "dsh.cmd"
                dsh_cmd.write_text("@echo off", encoding="utf-8")

                argv = resolve_dsh_command(str(dsh_cmd), profile="acp", extra_patches=["p1.yml"])
                self.assertEqual(
                    argv,
                    [str(node_exe.resolve()), str(bin_js.resolve()), "--profile", "acp", "--patch", "p1.yml"],
                )

    async def test_sessions_migration_from_agy_sessions_and_backend_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            legacy_file = root / "agy_sessions.json"
            new_file = root / "acp_sessions.json"
            legacy_file.write_text(
                json.dumps(
                    {
                        "conversations": {"USER1": "agy-conv-1", "USER1::persona:claude": "agy-conv-claude"},
                        "models": {"USER1": "claude-sonnet-5-5-high"},
                        "efforts": {"USER1": "high"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            agy_cfg = AcpBridgeConfig(backend="agy", sessions_file=str(new_file))
            agy_runner = AcpRunner(agy_cfg)
            self.assertEqual(agy_runner.get_conversation_id("USER1"), "agy-conv-1")
            self.assertEqual(agy_runner.effective_model("USER1"), "claude-sonnet-5-5-high")
            self.assertEqual(agy_runner.known_session_keys(), ["USER1"])

            dsh_cfg = AcpBridgeConfig(backend="dsh", prewarm_on_startup=False, sessions_file=str(new_file))
            dsh_runner = AcpRunner(dsh_cfg)
            self.assertIsNone(dsh_runner.get_conversation_id("USER1"))
            self.assertEqual(dsh_runner.effective_model("USER1"), "")
            dsh_runner._conversations[dsh_runner._conv_storage_key("USER1", "deepseek")] = "dsh-conv-99"
            await dsh_runner.set_model("USER1", '["deepseek-official","deepseek-v4-pro"]')
            await dsh_runner.set_effort("USER1", "max")
            saved = json.loads(new_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["conversations"]["USER1"], "agy-conv-1")
            self.assertEqual(saved["models"]["USER1"], "claude-sonnet-5-5-high")
            self.assertIn("USER1::backend:dsh", saved["models"])
            self.assertEqual(AcpRunner(agy_cfg).get_conversation_id("USER1"), "agy-conv-1")

    async def test_acp_backend_hot_switch_persistence_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sess_file = root / "acp_sessions.json"
            cfg = AcpBridgeConfig(
                backend="agy",
                model="gemini-4-neon-high",
                effort="xhigh",
                prewarm_on_startup=False,
                sessions_file=str(sess_file),
            )
            overrides = {
                "agy": [sys.executable, "-c", "pass"],
                "dsh": [sys.executable, "-c", "pass"],
            }
            runner = AcpRunner(cfg, command_overrides_by_backend=overrides)

            self.assertEqual(runner.effective_backend("U1"), "agy")
            self.assertEqual(runner.get_backend_override("U1"), "")
            self.assertEqual(runner.effective_model("U1"), "gemini-4-neon-high")
            self.assertEqual(runner.effective_effort("U1"), "xhigh")
            self.assertTrue(runner.supports_steering_for("U1"))
            self.assertTrue(runner.supports_usage_cli_for("U1"))
            self.assertIn("xhigh", [e[0] for e in runner.available_efforts("U1")])

            info = await runner.set_backend("U1", "dsh")
            self.assertTrue(info["changed"])
            self.assertEqual(info["old_backend"], "agy")
            self.assertEqual(info["new_backend"], "dsh")
            self.assertEqual(runner.effective_backend("U1"), "dsh")
            self.assertEqual(runner.get_backend_override("U1"), "dsh")
            self.assertEqual(runner.effective_model("U1"), "")
            self.assertEqual(runner.effective_effort("U1"), "")
            self.assertFalse(runner.supports_steering_for("U1"))
            self.assertFalse(runner.supports_usage_cli_for("U1"))
            self.assertEqual([e[0] for e in runner.available_efforts("U1")], ["off", "low", "high", "max"])

            saved = json.loads(sess_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["backends"]["U1"], "dsh")
            runner2 = AcpRunner(cfg, command_overrides_by_backend=overrides)
            self.assertEqual(runner2.effective_backend("U1"), "dsh")
            self.assertEqual(runner2.effective_model("U1"), "")

            info_def = await runner2.set_backend("U1", "default")
            self.assertTrue(info_def["changed"])
            self.assertEqual(info_def["new_backend"], "agy")
            self.assertEqual(runner2.get_backend_override("U1"), "")
            self.assertEqual(runner2.effective_model("U1"), "gemini-4-neon-high")

    def test_setup_logging_rotating_file_and_windowless_stderr_none(self) -> None:
        from mochipaw.main import _resolve_venv_python, _setup_logging, disable_windows_console_quick_edit

        self.assertIsInstance(disable_windows_console_quick_edit(), bool)
        self.assertTrue(Path(_resolve_venv_python(prefer_windowless=True)).is_file())

        root_logger = logging.getLogger()
        orig_handlers = list(root_logger.handlers)
        orig_level = root_logger.level
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "logs" / "mochipaw.log"
            try:
                with mock.patch.object(sys, "stderr", None):
                    _setup_logging("INFO", log_file=log_path)
                    logging.getLogger("mochipaw.test").info("windowless-log-ok")
                for h in list(root_logger.handlers):
                    h.flush()
                    h.close()
                root_logger.handlers.clear()
                self.assertTrue(log_path.is_file())
                self.assertIn("windowless-log-ok", log_path.read_text(encoding="utf-8"))
            finally:
                for h in list(root_logger.handlers):
                    try:
                        h.close()
                    except Exception:
                        pass
                root_logger.handlers = orig_handlers
                root_logger.setLevel(orig_level)

    def test_windowless_logging_avoids_stderr_duplication_and_supervisor_captures_crash(self) -> None:
        import io
        from mochipaw.main import _setup_logging, run_supervised_worker

        root_logger = logging.getLogger()
        orig_handlers = list(root_logger.handlers)
        orig_level = root_logger.level
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "logs" / "mochipaw.log"
            stderr_buf = io.StringIO()
            try:
                with (
                    mock.patch.dict(os.environ, {"MOCHIPAW_BACKGROUND": "1"}),
                    mock.patch.object(sys, "stderr", stderr_buf),
                ):
                    _setup_logging("INFO", log_file=log_path)
                    logging.getLogger("mochipaw.test").info("file-only-info")
                for h in list(root_logger.handlers):
                    h.flush()
                    h.close()
                root_logger.handlers.clear()
                self.assertIn("file-only-info", log_path.read_text(encoding="utf-8"))
                self.assertEqual(stderr_buf.getvalue(), "")
            finally:
                for h in list(root_logger.handlers):
                    try:
                        h.close()
                    except Exception:
                        pass
                root_logger.handlers = orig_handlers
                root_logger.setLevel(orig_level)

            if os.name == "nt":
                stderr_log = Path(td) / "logs" / "mochipaw_worker_stderr.log"
                real_popen = subprocess.Popen
                calls = {"n": 0}

                def _fake_popen(_cmd: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
                    calls["n"] += 1
                    if calls["n"] == 1:
                        script = "import sys; sys.exit(42)"
                    else:
                        script = "import sys; print('Traceback: boom-startup', file=sys.stderr); sys.exit(1)"
                    return real_popen([sys.executable, "-c", script], **kwargs)

                with (
                    mock.patch.dict(os.environ, {"MOCHIPAW_BACKGROUND": "1"}),
                    mock.patch("mochipaw.main.subprocess.Popen", side_effect=_fake_popen),
                    self.assertLogs("mochipaw.main", level="ERROR") as cm,
                ):
                    rc = run_supervised_worker(
                        "acp-qq",
                        config_path=Path(td) / "config.yaml",
                        respawn_delay=0.05,
                        stderr_log_path=stderr_log,
                    )
                self.assertEqual(rc, 1)
                self.assertEqual(calls["n"], 2)
                self.assertTrue(stderr_log.is_file())
                self.assertIn("Traceback: boom-startup", stderr_log.read_text(encoding="utf-8"))
                self.assertTrue(any("Traceback: boom-startup" in line for line in cm.output))

    async def test_agy_plugin_sync_false_skips_cli_hook_update_and_post_update_start(self) -> None:
        from mochipaw.bridge.lifecycle import RestartNotice, save_restart_notice
        from mochipaw.main import main as cli_main

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_file = root / "config_bot2.yaml"
            cfg_file.write_text(
                'acp_bridge:\n  backend: "agy"\n  agy_plugin_sync: false\n',
                encoding="utf-8",
            )
            with mock.patch("mochipaw.main.install_agy_plugin") as m_install:
                rc_skip = cli_main(["install-agy-plugin", "-c", str(cfg_file), "--only-when-agy"])
                self.assertEqual(rc_skip, 0)
                m_install.assert_not_called()

                m_install.return_value = {"plugin_dir": str(root / "p"), "mcp_mode": "http"}
                rc_explicit = cli_main(["install-agy-plugin", "-c", str(cfg_file)])
                self.assertEqual(rc_explicit, 0)
                m_install.assert_called_once()

            data_dir = root / "data"
            mock_script = root / "mock_acp_basic.py"
            mock_script.write_text(MOCK_ACP_BASIC_SCRIPT, encoding="utf-8")
            sync_calls = {"n": 0}

            def _fake_sync() -> dict[str, Any]:
                sync_calls["n"] += 1
                return {"plugin_dir": str(root)}

            async def _fake_pull(_repo: Path) -> GitUpdateResult:
                return GitUpdateResult(
                    ok=True,
                    updated=True,
                    old_commit="aaa1111",
                    new_commit="bbb2222",
                    new_oneline="bbb2222 feat",
                    changed_files=["src/mochipaw/main.py"],
                    commits_summary="bbb2222 feat",
                    deps_changed=False,
                )

            cfg = AppConfig(
                arknights=ArknightsConfig(enabled=False, mock_mode=True),
                runtime=RuntimeConfig(data_dir=str(data_dir), screenshot_dir=str(root / "shots")),
                qq_official=QQOfficialConfig(
                    app_id="1020002",
                    client_secret="secret_xyz",
                    allowed_openids=["OPENID_ADMIN"],
                    inbound_media_dir=str(root / "inbound"),
                    outbound_media_dir=str(root / "outbox"),
                ),
                acp_bridge=AcpBridgeConfig(
                    backend="agy",
                    agy_plugin_sync=False,
                    workdir=str(root),
                    prewarm_on_startup=False,
                    mcp_port=0,
                    sessions_file=str(data_dir / "acp_sessions.json"),
                ),
            )
            svc = AgyQQBridgeService(
                cfg,
                agy_command_override=[sys.executable, str(mock_script)],
                repo_dir=root,
                git_pull_override=_fake_pull,
                plugin_sync_override=_fake_sync,
            )
            reply = await svc._handle_update_command(
                OfficialQQMessage(msg_id="m_upd", user_openid="OPENID_ADMIN", text="/update"),
                "",
            )
            self.assertIn("跳过全局 AGY 插件同步", reply)
            self.assertEqual(sync_calls["n"], 0)

            save_restart_notice(
                data_dir,
                RestartNotice(trigger="update", openid="", prev_commit="aaa1111", target_commit="bbb2222"),
            )
            with mock.patch.object(svc.qq, "start_background"):
                await svc.start()
                try:
                    self.assertEqual(sync_calls["n"], 0)
                finally:
                    await svc.stop()

    def test_build_subprocess_env_strips_host_runtime_vars_and_job_object_lifecycle(self) -> None:
        from mochipaw.bridge.job_object import ProcessJobObject

        env = build_subprocess_env(
            proxy_url="none",
            base_env={
                "PATH": "C:\\Windows",
                "ELECTRON_RUN_AS_NODE": "1",
                "node_options": "--inspect",
                "NODE_PATH": "C:\\bad",
                "KEEP_ME": "ok",
            },
        )
        self.assertEqual(env["KEEP_ME"], "ok")
        for forbidden in ("ELECTRON_RUN_AS_NODE", "node_options", "NODE_PATH"):
            self.assertNotIn(forbidden, env)

        env_kept = build_subprocess_env(
            proxy_url="none",
            base_env={"NODE_OPTIONS": "--max-old-space-size=4096"},
            strip_host_runtime_env=False,
        )
        self.assertEqual(env_kept["NODE_OPTIONS"], "--max-old-space-size=4096")

        job = ProcessJobObject()
        try:
            self.assertFalse(job.assign_pid(None))
            self.assertFalse(job.assign_pid(0))
            self.assertFalse(job.assign_pid(-5))
            if os.name == "nt":
                self.assertTrue(job.active)
                proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                try:
                    assigned = job.assign_pid(proc.pid)
                    if assigned:
                        job.close()
                        self.assertFalse(job.active)
                        proc.wait(timeout=5.0)
                        self.assertIsNotNone(proc.returncode)
                    else:
                        proc.terminate()
                        proc.wait(timeout=5.0)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5.0)
        finally:
            job.close()
            job.close()

    def test_provider_registry_and_capabilities_contract(self) -> None:
        from mochipaw.bridge.providers import (
            SUPPORTED_BACKENDS,
            check_command_argv_available,
            get_provider,
            list_providers,
            normalize_backend_name,
            resolve_provider,
        )

        self.assertEqual(SUPPORTED_BACKENDS, ("agy", "dsh", "codex"))
        self.assertEqual([p.id for p in list_providers()], ["agy", "dsh", "codex"])
        self.assertEqual(normalize_backend_name("antigravity"), "agy")
        self.assertEqual(normalize_backend_name("deepseek-harness"), "dsh")
        self.assertEqual(normalize_backend_name("openai-codex"), "codex")
        self.assertEqual(normalize_backend_name("default"), "")
        with self.assertRaises(ValueError):
            normalize_backend_name("nonexistent")
        with self.assertRaises(KeyError):
            get_provider("nonexistent")
        self.assertEqual(resolve_provider("nonexistent").id, "agy")

        agy = get_provider("agy")
        dsh = get_provider("dsh")
        codex = get_provider("codex")
        self.assertTrue(agy.capabilities.requires_plugin_sync)
        self.assertTrue(agy.capabilities.supports_steering)
        self.assertTrue(agy.capabilities.supports_usage_cli)
        self.assertEqual(agy.format_conv_storage_key("U1", "gemini"), "U1")
        self.assertEqual(agy.format_conv_storage_key("U1", "claude"), "U1::persona:claude")

        self.assertFalse(dsh.capabilities.supports_steering)
        self.assertTrue(dsh.capabilities.supports_dynamic_mcp)
        self.assertFalse(dsh.capabilities.requires_plugin_sync)
        self.assertEqual(dsh.format_conv_storage_key("U1", "deepseek"), "U1::backend:dsh::persona:deepseek")

        self.assertTrue(codex.capabilities.supports_steering)
        self.assertTrue(codex.capabilities.supports_account_usage)
        self.assertTrue(codex.capabilities.uses_codex_protocol)
        self.assertEqual(codex.format_conv_storage_key("U1", ""), "U1::backend:codex")

        self.assertTrue(check_command_argv_available([sys.executable]))
        self.assertFalse(check_command_argv_available([]))
        self.assertFalse(check_command_argv_available(["__definitely_missing_binary_xyz__"]))

    async def test_message_channel_protocol_and_custom_channel_injection(self) -> None:
        from mochipaw.bot.channel import ChannelStream, MessageChannel
        from mochipaw.bot.qq_official import QQOfficialBotClient
        from mochipaw.bot.qq_stream import C2CStreamSession

        async def _noop_msg(_m: OfficialQQMessage) -> None:
            return None

        qq_client = QQOfficialBotClient(
            config=QQOfficialConfig(app_id="1", client_secret="s"),
            on_message=_noop_msg,
        )
        self.assertIsInstance(qq_client, MessageChannel)
        stream_obj = C2CStreamSession(qq_client, "U1", msg_id="m1")
        self.assertIsInstance(stream_obj, ChannelStream)
        await qq_client.close()

        class _DummyChannel:
            def __init__(self) -> None:
                self.started = False
                self.closed = False
                self.sent_texts: list[tuple[str, str, str | None]] = []
                self._streaming = False
                self._md_mode = "text"

            @property
            def effective_markdown_mode(self) -> str:
                return self._md_mode

            @property
            def native_markdown_supported(self) -> bool | None:
                return False

            @property
            def effective_streaming_enabled(self) -> bool:
                return self._streaming

            @property
            def stream_messages_supported(self) -> bool | None:
                return False

            def set_streaming_enabled(self, enabled: bool) -> bool:
                self._streaming = bool(enabled)
                return self._streaming

            def set_markdown_mode(self, mode: str) -> str:
                self._md_mode = mode
                return self._md_mode

            def start_background(self) -> None:
                self.started = True

            async def close(self) -> None:
                self.closed = True

            def can_stream_c2c(self, user_openid: str, reply_msg_id: str | None = None) -> bool:
                return False

            def open_c2c_stream(
                self,
                user_openid: str,
                *,
                reply_msg_id: str | None = None,
                event_id: str = "",
            ) -> ChannelStream | None:
                return None

            async def send_c2c_text(
                self,
                user_openid: str,
                text: str,
                reply_msg_id: str | None = None,
            ) -> list[dict[str, Any]]:
                self.sent_texts.append((user_openid, text, reply_msg_id))
                return []

            async def send_c2c_markdown(
                self,
                user_openid: str,
                text: str,
                reply_msg_id: str | None = None,
                mode_override: str | None = None,
            ) -> str:
                self.sent_texts.append((user_openid, text, reply_msg_id))
                return "text"

            async def send_c2c_image(
                self,
                user_openid: str,
                image_bytes: bytes,
                filename: str = "screenshot.jpg",
                caption: str = "",
                reply_msg_id: str | None = None,
            ) -> dict[str, Any]:
                return {}

            async def send_c2c_image_file(
                self,
                user_openid: str,
                file_path: str | Path,
                caption: str = "",
                reply_msg_id: str | None = None,
            ) -> dict[str, Any]:
                return {}

            async def send_c2c_local_file(
                self,
                user_openid: str,
                file_path: str | Path,
                filename: str = "",
                caption: str = "",
                reply_msg_id: str | None = None,
            ) -> dict[str, Any]:
                return {}

        dummy = _DummyChannel()
        self.assertIsInstance(dummy, MessageChannel)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = AppConfig(
                arknights=ArknightsConfig(enabled=False, mock_mode=True),
                runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                qq_official=QQOfficialConfig(
                    inbound_media_dir=str(root / "inbound"),
                    outbound_media_dir=str(root / "outbox"),
                ),
                acp_bridge=AcpBridgeConfig(
                    workdir=str(root),
                    prewarm_on_startup=False,
                    mcp_port=0,
                    sessions_file=str(root / "data" / "acp_sessions.json"),
                ),
            )
            svc = AgyQQBridgeService(cfg, channel=dummy, repo_dir=root)
            self.assertIs(svc.channel, dummy)
            self.assertIs(svc.qq, dummy)
            await svc.start()
            try:
                self.assertTrue(dummy.started)
                await svc.handle_inbound_message(
                    OfficialQQMessage(msg_id="m_help", user_openid="USER_X", text="/help")
                )
                self.assertEqual(len(dummy.sent_texts), 1)
                self.assertIn("MochiPaw", dummy.sent_texts[0][1])
            finally:
                await svc.stop()
            self.assertTrue(dummy.closed)


if __name__ == "__main__":
    unittest.main()
