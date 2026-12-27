from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mochipaw.bot.qq_official import OfficialQQMessage
from mochipaw.bridge.cli_updater import (
    CliCheckResult,
    CliUpdateResult,
    check_agy_update,
    check_codex_update,
    check_dsh_update,
    compare_versions,
    extract_version_string,
    parse_agy_changelog_latest,
    update_agy_cli,
    update_codex_cli,
    update_dsh_cli,
)
from mochipaw.bridge.service import AcpQQBridgeService
from mochipaw.config import (
    AcpBridgeConfig,
    AppConfig,
    ArknightsConfig,
    QQOfficialConfig,
    RuntimeConfig,
)


class CliUpdaterTests(unittest.IsolatedAsyncioTestCase):
    def test_extract_version_and_compare_semver_prerelease(self) -> None:
        self.assertEqual(extract_version_string("\x1b[32mv1.5.25\x1b[0m"), "1.5.25")
        self.assertEqual(extract_version_string("deepseek-harness 0.2.2-rc.1"), "0.2.2-rc.1")
        self.assertEqual(extract_version_string("no version here"), "")

        self.assertEqual(compare_versions("1.5.24", "1.5.25"), -1)
        self.assertEqual(compare_versions("1.5.25", "1.5.25"), 0)
        self.assertEqual(compare_versions("1.5.25", "1.5.24"), 1)

        # SemVer prerelease precedence: 0.2.2-rc.1 < 0.2.2-rc.5 < 0.2.2 < 0.2.3-alpha.4
        self.assertEqual(compare_versions("0.2.2-rc.1", "0.2.2-rc.5"), -1)
        self.assertEqual(compare_versions("0.2.2-rc.5", "0.2.2"), -1)
        self.assertEqual(compare_versions("0.2.2", "0.2.3-alpha.4"), -1)
        self.assertEqual(compare_versions("0.2.2-rc.5", "0.2.2-rc.10"), -1)

    def test_parse_agy_changelog_latest_selects_cli_section(self) -> None:
        sample_md = """# Changelog

## Antigravity App

### 2.99.0
- App release only

## Antigravity CLI

### 1.5.26
- CLI bug fixes

### 1.5.24
- Earlier CLI release

## IDE Extensions

### 9.9.9
- IDE only
"""
        self.assertEqual(parse_agy_changelog_latest(sample_md), "1.5.26")
        self.assertEqual(parse_agy_changelog_latest("## Other\n1.0.0"), "")

    async def test_check_and_update_agy_and_dsh_clis_with_mock_scripts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_file = root / "state.json"
            state_file.write_text(
                json.dumps({"agy": "1.5.24", "dsh": "0.2.2-rc.1"}),
                encoding="utf-8",
            )

            mock_agy = root / "mock_agy_cli.py"
            mock_agy.write_text(
                f"""import json, sys
from pathlib import Path
st = Path({str(state_file)!r})
data = json.loads(st.read_text(encoding="utf-8"))
if "--version" in sys.argv:
    print(data["agy"])
elif "update" in sys.argv:
    data["agy"] = "1.5.26"
    st.write_text(json.dumps(data), encoding="utf-8")
    print("Updated Antigravity CLI to 1.5.26")
""",
                encoding="utf-8",
            )

            mock_dsh = root / "mock_dsh_cli.py"
            mock_dsh.write_text(
                f"""import json, sys
from pathlib import Path
st = Path({str(state_file)!r})
data = json.loads(st.read_text(encoding="utf-8"))
if "--version" in sys.argv or "-V" in sys.argv:
    print(data["dsh"])
""",
                encoding="utf-8",
            )

            mock_npm = root / "mock_npm.py"
            mock_npm.write_text(
                f"""import json, sys
from pathlib import Path
st = Path({str(state_file)!r})
data = json.loads(st.read_text(encoding="utf-8"))
args = sys.argv[1:]
if len(args) >= 3 and args[0] == "view":
    print(json.dumps({{"latest": "0.2.2-rc.5", "alpha": "0.2.3-alpha.4"}}))
elif len(args) >= 3 and args[0] == "install":
    data["dsh"] = "0.2.2-rc.5"
    st.write_text(json.dumps(data), encoding="utf-8")
    print("added 1 package @deepseek-ai/dsh@0.2.2-rc.5")
""",
                encoding="utf-8",
            )

            class _Handler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    if self.path.startswith("/changelog.md"):
                        body = "## Antigravity CLI\n\n### 1.5.26\n- fixes\n".encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/markdown; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if self.path.startswith("/dist-tags"):
                        body = json.dumps({"latest": "0.2.2-rc.5", "alpha": "0.2.3-alpha.4"}).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    self.send_response(404)
                    self.end_headers()

            server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            port = server.server_port
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                cfg = AcpBridgeConfig(workdir=str(root), proxy_url="none")

                # 1. Both show update available
                agy_chk = await check_agy_update(
                    cfg,
                    agy_bin_override=[sys.executable, str(mock_agy)],
                    changelog_url=f"http://127.0.0.1:{port}/changelog.md",
                )
                self.assertTrue(agy_chk.installed)
                self.assertEqual(agy_chk.local_version, "1.5.24")
                self.assertEqual(agy_chk.latest_version, "1.5.26")
                self.assertTrue(agy_chk.has_update)

                dsh_chk = await check_dsh_update(
                    cfg,
                    dsh_cmd_override=[sys.executable, str(mock_dsh)],
                    npm_cmd_override=[sys.executable, str(mock_npm)],
                )
                self.assertTrue(dsh_chk.installed)
                self.assertEqual(dsh_chk.local_version, "0.2.2-rc.1")
                self.assertEqual(dsh_chk.latest_version, "0.2.2-rc.5")
                self.assertEqual(dsh_chk.extra_tags.get("alpha"), "0.2.3-alpha.4")
                self.assertTrue(dsh_chk.has_update)

                # 2. HTTP registry fallback when npm command fails
                bad_npm = root / "bad_npm.py"
                bad_npm.write_text("import sys; sys.exit(1)", encoding="utf-8")
                dsh_fallback = await check_dsh_update(
                    cfg,
                    dsh_cmd_override=[sys.executable, str(mock_dsh)],
                    npm_cmd_override=[sys.executable, str(bad_npm)],
                    registry_url=f"http://127.0.0.1:{port}/dist-tags",
                )
                self.assertEqual(dsh_fallback.latest_version, "0.2.2-rc.5")
                self.assertTrue(dsh_fallback.has_update)

                # 3. Perform updates and re-check -> up to date
                agy_upd = await update_agy_cli(cfg, agy_bin_override=[sys.executable, str(mock_agy)])
                self.assertTrue(agy_upd.ok)
                self.assertTrue(agy_upd.updated)
                self.assertEqual(agy_upd.old_version, "1.5.24")
                self.assertEqual(agy_upd.new_version, "1.5.26")

                dsh_upd = await update_dsh_cli(
                    cfg,
                    dsh_cmd_override=[sys.executable, str(mock_dsh)],
                    npm_cmd_override=[sys.executable, str(mock_npm)],
                )
                self.assertTrue(dsh_upd.ok)
                self.assertTrue(dsh_upd.updated)
                self.assertEqual(dsh_upd.old_version, "0.2.2-rc.1")
                self.assertEqual(dsh_upd.new_version, "0.2.2-rc.5")

                agy_chk2 = await check_agy_update(
                    cfg,
                    agy_bin_override=[sys.executable, str(mock_agy)],
                    changelog_url=f"http://127.0.0.1:{port}/changelog.md",
                )
                self.assertFalse(agy_chk2.has_update)

                dsh_chk2 = await check_dsh_update(
                    cfg,
                    dsh_cmd_override=[sys.executable, str(mock_dsh)],
                    npm_cmd_override=[sys.executable, str(mock_npm)],
                )
                self.assertFalse(dsh_chk2.has_update)

                # 4. Non-zero failure returns ok=False
                bad_upd = await update_dsh_cli(
                    cfg,
                    dsh_cmd_override=[sys.executable, str(mock_dsh)],
                    npm_cmd_override=[sys.executable, str(bad_npm)],
                )
                self.assertFalse(bad_upd.ok)
                self.assertFalse(bad_upd.updated)

                # 5. Codex npm check + update + MSIX guard
                state_file.write_text(
                    json.dumps({"agy": "1.5.26", "dsh": "0.2.2-rc.5", "codex": "0.130.0-alpha.4"}),
                    encoding="utf-8",
                )
                mock_codex = root / "mock_codex_cli.py"
                mock_codex.write_text(
                    f"""import json, sys
from pathlib import Path
st = Path({str(state_file)!r})
data = json.loads(st.read_text(encoding="utf-8"))
if "--version" in sys.argv:
    print("codex-cli " + data["codex"])
""",
                    encoding="utf-8",
                )
                mock_codex_npm = root / "mock_codex_npm.py"
                mock_codex_npm.write_text(
                    f"""import json, sys
from pathlib import Path
st = Path({str(state_file)!r})
data = json.loads(st.read_text(encoding="utf-8"))
args = sys.argv[1:]
if len(args) >= 3 and args[0] == "view":
    print(json.dumps({{"latest": "0.130.0", "alpha": "0.130.0-alpha.5"}}))
elif len(args) >= 3 and args[0] == "install":
    data["codex"] = "0.130.0"
    st.write_text(json.dumps(data), encoding="utf-8")
    print("added 1 package @openai/codex@0.130.0")
""",
                    encoding="utf-8",
                )
                codex_chk = await check_codex_update(
                    cfg,
                    codex_cmd_override=[sys.executable, str(mock_codex)],
                    npm_cmd_override=[sys.executable, str(mock_codex_npm)],
                )
                self.assertTrue(codex_chk.installed)
                self.assertEqual(codex_chk.local_version, "0.130.0-alpha.4")
                self.assertEqual(codex_chk.latest_version, "0.130.0")
                self.assertEqual(codex_chk.extra_tags.get("alpha"), "0.130.0-alpha.5")
                self.assertTrue(codex_chk.has_update)

                codex_upd = await update_codex_cli(
                    cfg,
                    codex_cmd_override=[sys.executable, str(mock_codex)],
                    npm_cmd_override=[sys.executable, str(mock_codex_npm)],
                )
                self.assertTrue(codex_upd.ok)
                self.assertTrue(codex_upd.updated)
                self.assertEqual(codex_upd.new_version, "0.130.0")

                # Desktop/MSIX install refuses destructive npm overwrite when no override is passed
                desktop_dir = root / "OpenAI" / "Codex" / "bin"
                desktop_dir.mkdir(parents=True)
                fake_desktop_exe = desktop_dir / "codex.exe"
                fake_desktop_exe.write_text("stub", encoding="utf-8")
                cfg_desktop = AcpBridgeConfig(workdir=str(root), codex_bin=str(fake_desktop_exe), proxy_url="none")
                msix_guard = await update_codex_cli(cfg_desktop, npm_cmd_override=[sys.executable, str(mock_codex_npm)])
                self.assertTrue(msix_guard.ok)
                self.assertFalse(msix_guard.updated)
                self.assertIn("桌面端", msix_guard.output)
            finally:
                server.shutdown()
                server.server_close()

    async def test_service_update_check_and_cli_update_commands(self) -> None:
        mock_acp_script = r'''
import json, sys
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}}), flush=True)
    elif method in ("session/new", "session/resume"):
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": "s-1",
                "configOptions": [
                    {
                        "id": "model",
                        "category": "model",
                        "currentValue": '["deepseek-official","deepseek-v4-pro"]',
                        "options": [{"value": '["deepseek-official","deepseek-v4-pro"]', "name": "DeepSeek-V4-Pro"}],
                    }
                ],
            },
        }), flush=True)
    elif method in ("session/set_mode", "session/close"):
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}), flush=True)
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acp_py = root / "mock_acp.py"
            acp_py.write_text(mock_acp_script, encoding="utf-8")

            check_calls: list[str] = []
            update_events: list[tuple[str, bool]] = []

            cfg = AppConfig(
                qq_official=QQOfficialConfig(
                    app_id="APP1",
                    client_secret="SEC1",
                    allowed_openids=["ADMIN_1"],
                ),
                acp_bridge=AcpBridgeConfig(
                    backend="dsh",
                    workdir=str(root),
                    mcp_port=0,
                    idle_timeout_seconds=-1,
                    prewarm_on_startup=False,
                    sessions_file=str(root / "data" / "acp_sessions.json"),
                ),
                arknights=ArknightsConfig(maa_dir=str(root / "maa"), mock_mode=True),
                runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
            )

            svc_holder: list[AcpQQBridgeService] = []

            async def _fake_check(target: str) -> CliCheckResult:
                check_calls.append(target)
                if target == "agy":
                    return CliCheckResult(
                        tool="agy",
                        installed=True,
                        local_version="1.5.24",
                        latest_version="1.5.25",
                        has_update=True,
                    )
                if target == "codex":
                    return CliCheckResult(
                        tool="codex",
                        installed=True,
                        local_version="0.130.0-alpha.4",
                        latest_version="0.130.0",
                        has_update=True,
                    )
                return CliCheckResult(
                    tool="dsh",
                    installed=True,
                    local_version="0.2.2-rc.1",
                    latest_version="0.2.2-rc.5",
                    has_update=True,
                    extra_tags={"alpha": "0.2.3-alpha.4"},
                )

            async def _fake_update(target: str) -> CliUpdateResult:
                svc = svc_holder[0]
                # Warm subprocess for target MUST already be closed before updater runs!
                warm_during_update = any(
                    getattr(p, "backend", None) == target and p.alive for p in svc.acp._processes.values()
                )
                update_events.append((target, warm_during_update))
                return CliUpdateResult(
                    tool=target,
                    ok=True,
                    updated=True,
                    old_version="0.2.2-rc.1" if target == "dsh" else ("0.130.0-alpha.4" if target == "codex" else "1.5.24"),
                    new_version="0.2.2-rc.5" if target == "dsh" else ("0.130.0" if target == "codex" else "1.5.25"),
                )

            svc = AcpQQBridgeService(
                config=cfg,
                acp_command_overrides={
                    "agy": [sys.executable, str(acp_py)],
                    "dsh": [sys.executable, str(acp_py)],
                },
                repo_dir=root,
                cli_check_override=_fake_check,
                cli_update_override=_fake_update,
            )
            svc_holder.append(svc)

            try:
                # 1. /update check & /version report AGY, DSH, Codex + alpha tag
                chk_txt = await svc._handle_quick_command(OfficialQQMessage(msg_id="m1", user_openid="GUEST_1", text="/update check"))
                assert chk_txt is not None
                self.assertIn("1.5.24 -> 1.5.25", chk_txt)
                self.assertIn("0.2.2-rc.1 -> 0.2.2-rc.5", chk_txt)
                self.assertIn("0.130.0-alpha.4 -> 0.130.0", chk_txt)
                self.assertIn("0.2.3-alpha.4", chk_txt)
                self.assertEqual(check_calls, ["agy", "dsh", "codex"])

                ver_dsh = await svc._handle_quick_command(OfficialQQMessage(msg_id="m2", user_openid="GUEST_1", text="/version dsh"))
                assert ver_dsh is not None
                self.assertIn("DSH (@deepseek-ai/dsh)", ver_dsh)
                self.assertNotIn("AGY (Antigravity CLI)", ver_dsh)

                # 2. Non-admin is blocked from /update dsh and /update agy
                denied = await svc._handle_quick_command(OfficialQQMessage(msg_id="m3", user_openid="GUEST_1", text="/update dsh"))
                assert denied is not None
                self.assertIn("权限不足", denied)
                self.assertEqual(update_events, [])

                # 3. Busy guard refuses /update dsh while a turn is active
                svc.acp._busy_keys.add("ADMIN_1")
                try:
                    busy_msg = await svc._handle_quick_command(
                        OfficialQQMessage(msg_id="m4", user_openid="ADMIN_1", text="/update dsh")
                    )
                    assert busy_msg is not None
                    self.assertIn("正在进行的对话轮次", busy_msg)
                finally:
                    svc.acp._busy_keys.discard("ADMIN_1")

                # 4. Warm DSH subprocess + model cache are cleared before running /update dsh, without restarting MochiPaw
                await svc.acp.prewarm("ADMIN_1")
                self.assertTrue(svc.acp.is_process_warm("ADMIN_1"))
                self.assertIn("dsh", svc.acp._cached_models_by_backend)

                upd_dsh = await svc._handle_quick_command(OfficialQQMessage(msg_id="m5", user_openid="ADMIN_1", text="/update dsh"))
                assert upd_dsh is not None
                self.assertIn("DSH 已更新：0.2.2-rc.1 → 0.2.2-rc.5", upd_dsh)
                self.assertIn("无需重启", upd_dsh)
                self.assertFalse(svc.restart_requested)
                self.assertNotIn("dsh", svc.acp._cached_models_by_backend)
                self.assertEqual(update_events, [("dsh", False)])

                # 5. /update cli runs agy, dsh & codex sequentially
                upd_cli = await svc._handle_quick_command(OfficialQQMessage(msg_id="m6", user_openid="ADMIN_1", text="/update cli"))
                assert upd_cli is not None
                self.assertIn("AGY 已更新：1.5.24 → 1.5.25", upd_cli)
                self.assertIn("DSH 已更新：0.2.2-rc.1 → 0.2.2-rc.5", upd_cli)
                self.assertIn("Codex 已更新：0.130.0-alpha.4 → 0.130.0", upd_cli)
                self.assertEqual(update_events[1:], [("agy", False), ("dsh", False), ("codex", False)])
                self.assertFalse(svc.restart_requested)

                # 6. /help links to /help admin, which advertises /version and /update check|agy|dsh|codex|cli
                help_txt = await svc._handle_quick_command(OfficialQQMessage(msg_id="m7", user_openid="ADMIN_1", text="/help"))
                assert help_txt is not None
                self.assertIn("/help admin", help_txt)
                help_admin = await svc._handle_quick_command(OfficialQQMessage(msg_id="m8", user_openid="ADMIN_1", text="/help admin"))
                assert help_admin is not None
                self.assertIn("/version", help_admin)
                self.assertIn("/update [check|agy|dsh|codex|cli|force]", help_admin)
            finally:
                await svc.acp.shutdown()


if __name__ == "__main__":
    unittest.main()
