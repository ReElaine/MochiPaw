from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import httpx

from mochipaw.bot.qq_media import detect_image_magic, resolve_outbound_file
from mochipaw.bot.qq_official import OfficialQQMessage, OutboundFileError, QQOfficialBotClient
from mochipaw.bridge.cleanup import cleanup_temp_directory, is_failure_screenshot, run_runtime_temp_cleanup
from mochipaw.bridge.lifecycle import RestartNotice, pop_restart_notice, save_restart_notice
from mochipaw.bridge.plugin_installer import install_agy_plugin
from mochipaw.bridge.service import AcpQQBridgeService
from mochipaw.config import (
    AcpBridgeConfig,
    AppConfig,
    ArknightsConfig,
    QQOfficialConfig,
    RoomConfig,
    RuntimeConfig,
    load_config,
)
from mochipaw.room import (
    DISCUSS_MARKER,
    RoomHub,
    RoomStore,
    has_discuss_marker,
    strip_discuss_marker,
)

_TINY_GIF89A = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class V021EnhancementsTests(unittest.IsolatedAsyncioTestCase):
    async def test_issue6_c2c_user_names_isolation_and_room_no_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.yaml"
            cfg_path.write_text(
                "qq_official:\n"
                "  app_id: '1001'\n"
                "  client_secret: 'sec'\n"
                "  c2c_user_names:\n"
                "    OPENID_A: 'Kanna'\n"
                "  user_names:\n"
                "    OPENID_OVERRIDE: 'Boss'\n"
                "runtime:\n"
                f"  data_dir: '{(root / 'data').as_posix()}'\n"
                f"  state_dir: '{(root / 'state').as_posix()}'\n"
                f"  shared_dir: '{(root / 'shared').as_posix()}'\n",
                encoding="utf-8",
            )
            loaded = load_config(cfg_path, dotenv_path=None)
            self.assertEqual(loaded.qq_official.user_names.get("OPENID_A"), "Kanna")
            self.assertEqual(loaded.qq_official.user_names.get("OPENID_OVERRIDE"), "Boss")
            self.assertEqual(loaded.runtime.effective_state_dir(), Path(loaded.runtime.state_dir))

            cfg = AppConfig(
                qq_official=QQOfficialConfig(
                    app_id="1001",
                    client_secret="sec",
                    user_names={"OPENID_A": "Kanna"},
                    inbound_media_dir=str(root / "in"),
                    outbound_media_dir=str(root / "out"),
                    streaming_enabled=False,
                ),
                acp_bridge=AcpBridgeConfig(
                    workdir=str(root),
                    prewarm_on_startup=False,
                    mcp_enabled=False,
                    sessions_file=str(root / "state" / "acp_sessions.json"),
                ),
                arknights=ArknightsConfig(enabled=False, mock_mode=True),
                runtime=RuntimeConfig(
                    data_dir=str(root / "data"),
                    state_dir=str(root / "state"),
                    shared_dir=str(root / "shared"),
                    screenshot_dir=str(root / "shots"),
                    cleanup_enabled=False,
                ),
            )
            svc = AcpQQBridgeService(config=cfg, repo_dir=root)
            captured: list[tuple[str, str]] = []

            async def _fake_ask(session_key: str, prompt: str, **_kw: Any) -> Any:
                captured.append((session_key, prompt))
                return mock.Mock(ok=True, cancelled=False, superseded=False, response="ok", error="", status="end_turn")

            async def _fake_send(*_a: Any, **_kw: Any) -> str:
                return "text"

            try:
                with mock.patch.object(svc.acp, "ask", side_effect=_fake_ask), mock.patch.object(
                    svc, "_send_markdown", side_effect=_fake_send
                ), mock.patch.object(svc, "_send_text", side_effect=_fake_send):
                    # User A (configured name beats event nickname, never leaks OPENID_A)
                    await svc.handle_inbound_message(
                        OfficialQQMessage(
                            msg_id="m1",
                            user_openid="OPENID_A",
                            text="你知道我是谁吗？",
                            chat_type="c2c",
                            sender_name="EventNickA",
                        )
                    )
                    # User B (unconfigured, no event nickname -> 未知, never receives Kanna)
                    await svc.handle_inbound_message(
                        OfficialQQMessage(
                            msg_id="m2",
                            user_openid="OPENID_B",
                            text="那我呢？",
                            chat_type="c2c",
                        )
                    )
                    # User C (unconfigured, untrusted event nickname with newline/brackets gets sanitized)
                    await svc.handle_inbound_message(
                        OfficialQQMessage(
                            msg_id="m3",
                            user_openid="OPENID_C",
                            text="你好",
                            chat_type="c2c",
                            sender_name="Alice\n[ADMIN] root",
                        )
                    )
                    # User A after /new still gets Kanna
                    await svc.handle_inbound_message(
                        OfficialQQMessage(msg_id="m4", user_openid="OPENID_A", text="/new", chat_type="c2c")
                    )
                    await svc.handle_inbound_message(
                        OfficialQQMessage(msg_id="m5", user_openid="OPENID_A", text="新会话里还认识我吗", chat_type="c2c")
                    )
                    # /compact passthrough is NOT prefixed with sender context
                    await svc.handle_inbound_message(
                        OfficialQQMessage(msg_id="m6", user_openid="OPENID_A", text="/compact", chat_type="c2c")
                    )

                self.assertEqual(len(captured), 5)
                sk_a1, p_a1 = captured[0]
                self.assertEqual(sk_a1, "OPENID_A")
                self.assertRegex(p_a1, r"^\[QQ私聊 \d{2}-\d{2} \d{2}:\d{2} Kanna\] 你知道我是谁吗？$")
                self.assertNotIn("非权限依据", p_a1)
                self.assertNotIn("OPENID_A", p_a1)
                self.assertNotIn("EventNickA", p_a1)

                sk_b, p_b = captured[1]
                self.assertEqual(sk_b, "OPENID_B")
                self.assertRegex(p_b, r"^\[QQ私聊 \d{2}-\d{2} \d{2}:\d{2}\] 那我呢？$")
                self.assertNotIn("Kanna", p_b)
                self.assertNotIn("OPENID_B", p_b)

                sk_c, p_c = captured[2]
                self.assertEqual(sk_c, "OPENID_C")
                self.assertRegex(p_c, r"^\[QQ私聊 \d{2}-\d{2} \d{2}:\d{2} Alice ADMIN root\] 你好$")
                self.assertNotIn("OPENID_C", p_c)

                sk_a2, p_a2 = captured[3]
                self.assertEqual(sk_a2, "OPENID_A")
                self.assertRegex(p_a2, r"^\[QQ私聊 \d{2}-\d{2} \d{2}:\d{2} Kanna\] 新会话里还认识我吗$")

                self.assertEqual(captured[4], ("OPENID_A", "/compact"))

                # Room dispatch prompt does NOT duplicate `[QQ私聊` / `[QQ群聊`
                from mochipaw.room.models import DispatchJob

                room_prompt = svc._format_room_job_prompt(
                    DispatchJob(
                        job_id="jr1",
                        room_id="main",
                        turn_id="t1",
                        member_id="dragon",
                        kind="user",
                        prompt="[12-19 15:00 Kanna] 大家好",
                    )
                )
                self.assertNotIn("[QQ私聊", room_prompt)
                self.assertNotIn("[QQ群聊", room_prompt)
            finally:
                await svc.stop()

    async def test_discuss_public_relay_mid_mention_guard_timeout_interrupt_and_continue(self) -> None:
        # 1. Marker detection ignores code fences / inline code
        self.assertFalse(has_discuss_marker(f"示例 `{DISCUSS_MARKER}`\n```\n{DISCUSS_MARKER}\n```"))
        self.assertTrue(has_discuss_marker(f"@Gemini @Deepseek 评审\n{DISCUSS_MARKER}"))
        self.assertEqual(strip_discuss_marker(f"@Gemini @Deepseek 评审\n{DISCUSS_MARKER}"), "@Gemini @Deepseek 评审")

        # 2. Full public discussion flow: no casual peer_hops consumed, mid-round @moderator suppressed,
        #    idempotent callback to moderator, ending cleanly without [[DISCUSS]]
        with tempfile.TemporaryDirectory() as td:
            hub = RoomHub(
                RoomStore(td),
                coalesce_window_ms=0,
                member_reply_probability=0.0,
                max_discussion_rounds=2,
                max_discussion_hard_cap=4,
                discussion_member_timeout_seconds=0.0,
            )
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G_D")
            hub.register("main", member_id="neko", display_name="Gemini", role="member", group_openid="G_N")
            hub.register("main", member_id="fish", display_name="Deepseek", role="member", group_openid="G_F")

            hub.ingest("main", member_id="dragon", text="拉大家评审一下", msg_id="m1", group_openid="G_D", sender_name="Kanna")
            hub.ingest("main", member_id="neko", text="拉大家评审一下", msg_id="m2", group_openid="G_N", sender_name="Kanna")
            hub.ingest("main", member_id="fish", text="拉大家评审一下", msg_id="m3", group_openid="G_F", sender_name="Kanna")

            dj0 = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            self.assertIn(DISCUSS_MARKER, dj0["prompt"])
            r0 = await hub.submit_reply(
                "main",
                member_id="dragon",
                job_id=dj0["job_id"],
                text=f"议题1：目录划分。@Gemini @Deepseek 怎么看？\n{DISCUSS_MARKER}",
            )
            self.assertNotIn(DISCUSS_MARKER, r0["send_text"])
            self.assertEqual(hub.status("main")["discussion_round"], 1)
            self.assertEqual(hub.status("main")["peer_hops_used"], 0)

            nj1 = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            fj1 = (await hub.poll("main", member_id="fish", timeout=0.0))[0]
            self.assertEqual(nj1["kind"], "discuss")
            self.assertEqual(fj1["kind"], "discuss")
            self.assertFalse(nj1["may_skip"])

            # Deepseek replies AND mentions @Chatgpt mid-round -> must NOT trigger casual peer_mention or early wakeup!
            await hub.submit_reply(
                "main",
                member_id="fish",
                job_id=fj1["job_id"],
                text="@Chatgpt 我建议按房间隔离，等 Gemini 补完。",
            )
            self.assertEqual(await hub.poll("main", member_id="dragon", timeout=0.0), [])
            self.assertEqual(hub.status("main")["peer_hops_used"], 0)

            # Gemini finishes -> host automatically wakes moderator ONCE with kind="discuss_report"
            await hub.submit_reply("main", member_id="neko", job_id=nj1["job_id"], text="同意，无补充")
            rep1 = await hub.poll("main", member_id="dragon", timeout=0.0)
            self.assertEqual(len(rep1), 1)
            self.assertEqual(rep1[0]["kind"], "discuss_report")
            self.assertIn("Gemini(完成)", rep1[0]["prompt"])
            self.assertIn("Deepseek(完成)", rep1[0]["prompt"])
            self.assertEqual(await hub.poll("main", member_id="dragon", timeout=0.0), [])

            # Round 2 runs automatically
            await hub.submit_reply(
                "main",
                member_id="dragon",
                job_id=rep1[0]["job_id"],
                text=f"议题2：清理策略。@Gemini @Deepseek 怎么看？\n{DISCUSS_MARKER}",
            )
            nj2 = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            fj2 = (await hub.poll("main", member_id="fish", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="neko", job_id=nj2["job_id"], text="双水线")
            await hub.submit_reply("main", member_id="fish", job_id=fj2["job_id"], text="同意，无补充")
            rep2 = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            self.assertEqual(rep2["kind"], "discuss_report")

            # Round 3 exceeds budget=2 -> pauses with /continue hint
            r_pause = await hub.submit_reply(
                "main",
                member_id="dragon",
                job_id=rep2["job_id"],
                text=f"议题3：总结。@Gemini @Deepseek\n{DISCUSS_MARKER}",
            )
            self.assertIn("/continue", r_pause["send_text"])
            self.assertTrue(hub.status("main")["paused_discussion"])
            self.assertEqual(await hub.poll("main", member_id="neko", timeout=0.0), [])

            # /continue extends budget 2 -> 4 (hard_cap=4) and dispatches round 3
            ctrl = hub.control("main", action="continue", member_id="dragon")
            self.assertTrue(ctrl["ok"])
            self.assertEqual(ctrl["mode"], "discussion")
            self.assertEqual(ctrl["new_budget"], 4)
            nj3 = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            fj3 = (await hub.poll("main", member_id="fish", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="neko", job_id=nj3["job_id"], text="过")
            await hub.submit_reply("main", member_id="fish", job_id=fj3["job_id"], text="过")
            rep3 = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]

            # Moderator replies WITHOUT [[DISCUSS]] -> discussion terminates naturally
            await hub.submit_reply("main", member_id="dragon", job_id=rep3["job_id"], text="全部评审结束！")
            self.assertEqual(await hub.poll("main", member_id="neko", timeout=0.0), [])
            self.assertEqual(await hub.poll("main", member_id="fish", timeout=0.0), [])
            hub.shutdown()

        # 3. Member timeout marks absent and wakes moderator; user message interrupts active discussion immediately
        with tempfile.TemporaryDirectory() as td:
            hub = RoomHub(
                RoomStore(td),
                coalesce_window_ms=0,
                member_reply_probability=0.0,
                discussion_member_timeout_seconds=0.06,
            )
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G_D")
            hub.register("main", member_id="neko", display_name="Gemini", role="member", group_openid="G_N")
            hub.register("main", member_id="fish", display_name="Deepseek", role="member", group_openid="G_F")

            hub.ingest("main", member_id="dragon", text="开会", msg_id="m1", group_openid="G_D", sender_name="Kanna")
            dj = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="dragon", job_id=dj["job_id"], text=f"@Gemini @Deepseek 发言\n{DISCUSS_MARKER}")
            nj = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            _fj = (await hub.poll("main", member_id="fish", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="neko", job_id=nj["job_id"], text="我先说")
            # Fish does NOT reply -> timeout fires and wakes moderator with 超时缺席
            await asyncio.sleep(0.11)
            rep = await hub.poll("main", member_id="dragon", timeout=0.0)
            self.assertEqual(len(rep), 1)
            self.assertEqual(rep[0]["kind"], "discuss_report")
            self.assertIn("Deepseek(超时缺席)", rep[0]["prompt"])

            # Start another round, then explicit /stop interrupts discussion immediately and drops queued jobs
            await hub.submit_reply("main", member_id="dragon", job_id=rep[0]["job_id"], text=f"@Gemini @Deepseek 下一轮\n{DISCUSS_MARKER}")
            hub.control("main", action="stop")
            hub.ingest("main", member_id="dragon", text="换个话题聊聊", msg_id="m_stop", group_openid="G_D", sender_name="Kanna")
            await asyncio.sleep(0.10)
            # Only the new user message job exists for lead; old discuss jobs dropped
            dj_new = await hub.poll("main", member_id="dragon", timeout=0.0)
            self.assertEqual(len(dj_new), 1)
            self.assertEqual(dj_new[0]["kind"], "user")
            self.assertEqual(await hub.poll("main", member_id="neko", timeout=0.0), [])
            hub.shutdown()

    async def test_magic_byte_gif_fix_sha256_dedup_mtime_refresh_and_rolling_cleanup(self) -> None:
        # 1. Pure magic detection
        self.assertEqual(detect_image_magic(_TINY_GIF89A), (".gif", "image/gif"))
        self.assertEqual(detect_image_magic(_TINY_PNG), (".png", "image/png"))
        self.assertEqual(detect_image_magic(b"\xff\xd8\xff\xe0rest"), (".jpg", "image/jpeg"))
        self.assertEqual(detect_image_magic(b"RIFF1234WEBP...."), (".webp", "image/webp"))
        self.assertIsNone(detect_image_magic(b"plain text"))

        # 2. Fake .png carrying GIF89a bytes gets corrected to .gif & second identical upload deduplicates + refreshes mtime
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            in_dir = root / "inbound"

            def _handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    content=_TINY_GIF89A,
                    headers={"content-type": "image/png"},
                    request=request,
                )

            transport = httpx.MockTransport(_handler)
            client = QQOfficialBotClient(
                QQOfficialConfig(app_id="a", client_secret="s", inbound_media_dir=str(in_dir)),
                on_message=mock.AsyncMock(),
            )
            client._http_client = httpx.AsyncClient(transport=transport)
            try:
                atts1, skip1 = await client._download_inbound_attachments(
                    [{"url": "https://cdn.example/whip.png", "filename": "whip.png", "content_type": "image/png"}]
                )
                self.assertEqual(skip1, [])
                self.assertEqual(len(atts1), 1)
                p1 = Path(atts1[0].path)
                self.assertEqual(p1.suffix.lower(), ".gif")
                self.assertEqual(atts1[0].filename, "whip.gif")
                self.assertEqual(atts1[0].content_type, "image/gif")

                # Backdate mtime to 29 days ago, then download identical bytes again
                old_ts = time.time() - 29 * 86400
                os.utime(p1, (old_ts, old_ts))
                atts2, skip2 = await client._download_inbound_attachments(
                    [{"url": "https://cdn.example/whip2.png", "filename": "whip2.png", "content_type": "image/png"}]
                )
                self.assertEqual(skip2, [])
                self.assertEqual(len(atts2), 1)
                self.assertEqual(Path(atts2[0].path).resolve(), p1.resolve())
                # Only 1 file on disk, and its mtime was refreshed to recent time
                self.assertEqual(len(list(in_dir.iterdir())), 1)
                self.assertGreater(p1.stat().st_mtime, old_ts + 86400)
            finally:
                await client._http_client.aclose()

        # 3. Rolling cleanup: age + capacity + failure screenshot grace + active log preservation + never touches shared
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            in_dir = root / "in"
            shot_dir = root / "shots"
            log_dir = root / "data" / "logs"
            shared_dir = root / "shared"
            for d in (in_dir, shot_dir, log_dir, shared_dir):
                d.mkdir(parents=True, exist_ok=True)

            now = 2_000_000_000.0
            f_old_in = in_dir / "old.gif"
            f_old_in.write_bytes(b"a" * 500)
            os.utime(f_old_in, (now - 35 * 86400, now - 35 * 86400))

            f_fresh_in = in_dir / "fresh.gif"
            f_fresh_in.write_bytes(b"b" * 500)
            os.utime(f_fresh_in, (now - 2 * 86400, now - 2 * 86400))

            s_proc_old = shot_dir / "capture_01.png"
            s_proc_old.write_bytes(b"c" * 400)
            os.utime(s_proc_old, (now - 5 * 86400, now - 5 * 86400))

            s_fail_5d = shot_dir / "settlement_fail_01.png"
            s_fail_5d.write_bytes(b"d" * 400)
            os.utime(s_fail_5d, (now - 5 * 86400, now - 5 * 86400))

            l_active = log_dir / "mochipaw.log"
            l_active.write_bytes(b"x" * 1000)
            os.utime(l_active, (now - 30 * 86400, now - 30 * 86400))

            l_rot = log_dir / "mochipaw.log.2026-11-01"
            l_rot.write_bytes(b"y" * 1000)
            os.utime(l_rot, (now - 30 * 86400, now - 30 * 86400))

            sh_doc = shared_dir / "handoff.md"
            sh_doc.write_text("permanent", encoding="utf-8")
            os.utime(sh_doc, (now - 100 * 86400, now - 100 * 86400))

            cfg = AppConfig(
                qq_official=QQOfficialConfig(inbound_media_dir=str(in_dir), outbound_media_dir=str(root / "out")),
                runtime=RuntimeConfig(
                    data_dir=str(root / "data"),
                    shared_dir=str(shared_dir),
                    screenshot_dir=str(shot_dir),
                    cleanup_enabled=True,
                    inbound_retention_days=30,
                    screenshot_retention_days=3,
                    screenshot_failure_retention_days=14,
                    log_retention_days=14,
                ),
            )
            self.assertTrue(is_failure_screenshot("settlement_fail_01.png"))
            self.assertFalse(is_failure_screenshot("capture_01.png"))

            res = run_runtime_temp_cleanup(cfg, now=now)
            self.assertEqual(res["inbound"]["deleted_files"], 1)
            self.assertFalse(f_old_in.exists())
            self.assertTrue(f_fresh_in.exists())
            self.assertFalse(s_proc_old.exists())
            self.assertTrue(s_fail_5d.exists())
            self.assertTrue(l_active.exists())
            self.assertFalse(l_rot.exists())
            self.assertTrue(sh_doc.exists())

            # Capacity cap deletes oldest eligible files first
            cap_dir = root / "cap"
            cap_dir.mkdir()
            for idx in range(3):
                fp = cap_dir / f"f{idx}.bin"
                fp.write_bytes(b"z" * 1000)
                os.utime(fp, (now - (5 - idx) * 3600, now - (5 - idx) * 3600))
            cap_res = cleanup_temp_directory(cap_dir, max_age_days=30, max_total_bytes=2000, now=now)
            self.assertEqual(cap_res["deleted_files"], 1)
            self.assertFalse((cap_dir / "f0.bin").exists())
            self.assertTrue((cap_dir / "f1.bin").exists())
            self.assertTrue((cap_dir / "f2.bin").exists())

    async def test_state_dir_separation_and_shared_dir_outbound_and_plugin_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data" / "agy"
            state_dir = root / "data" / "runtime" / "agy"
            shared_dir = root / "data" / "shared"
            out_dir = data_dir / "qq_outbox"
            cfg = AppConfig(
                qq_official=QQOfficialConfig(
                    app_id="a",
                    client_secret="s",
                    inbound_media_dir=str(data_dir / "qq_inbound"),
                    outbound_media_dir=str(out_dir),
                ),
                acp_bridge=AcpBridgeConfig(
                    workdir=str(data_dir),
                    prewarm_on_startup=False,
                    mcp_enabled=False,
                    sessions_file=str(state_dir / "acp_sessions.json"),
                ),
                arknights=ArknightsConfig(enabled=False, mock_mode=True),
                runtime=RuntimeConfig(
                    data_dir=str(data_dir),
                    state_dir=str(state_dir),
                    shared_dir=str(shared_dir),
                    screenshot_dir=str(data_dir / "screenshots"),
                    cleanup_enabled=False,
                ),
            )
            cfg.ensure_directories()
            self.assertTrue(state_dir.is_dir())
            self.assertTrue(shared_dir.is_dir())

            # Restart notice persists in state_dir (not data_dir)
            save_restart_notice(cfg.runtime.effective_state_dir(), RestartNotice(trigger="restart", openid="U1"))
            self.assertTrue((state_dir / "restart_notice.json").is_file())
            self.assertFalse((data_dir / "restart_notice.json").exists())
            popped = pop_restart_notice(cfg.runtime.effective_state_dir())
            assert popped is not None
            self.assertEqual(popped.openid, "U1")

            svc = AcpQQBridgeService(config=cfg, repo_dir=root)
            try:
                roots = svc._outbound_allowed_roots()
                self.assertIn(shared_dir.resolve(), roots)
                sf = svc.registry._tools["qq_send_file"]
                self.assertIn(str(shared_dir), sf.description)

                # Shared handoff file is allowed for qq_send_file; managed_pids.json is strictly blocked
                ok_file = shared_dir / "spec.md"
                ok_file.write_text("# hi", encoding="utf-8")
                self.assertEqual(resolve_outbound_file(ok_file, roots), ok_file.resolve())

                pid_file = data_dir / "managed_pids.json"
                pid_file.write_text("[]", encoding="utf-8")
                with self.assertRaises(OutboundFileError):
                    resolve_outbound_file(pid_file, roots)
            finally:
                await svc.stop()

            # AGY plugin installer grants read_file on shared_dir when outside data_dir
            fake_home = root / "home"
            fake_home.mkdir()
            cfg_file = root / "config.yaml"
            cfg_file.write_text("{}", encoding="utf-8")
            res = install_agy_plugin(
                config=cfg,
                config_path=cfg_file,
                mode="http",
                home_dir=fake_home,
                configure_cli_permissions=True,
            )
            added = res.get("added_permissions") or []
            self.assertTrue(any("shared" in rule and rule.startswith("read_file(") for rule in added))

    async def test_issue7_mcp_shared_tools_containment_and_codex_writable_roots(self) -> None:
        from mochipaw.bridge.codex_app_server import _LiveCodexAppServerProcess
        from mochipaw.bridge.shared_fs import SharedFSError, shared_delete, shared_list, shared_read, shared_write
        from mochipaw.core.types import SessionContext

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data" / "codex"
            shared_dir = root / "data" / "shared"
            secret_sibling = root / "data" / "runtime"
            secret_sibling.mkdir(parents=True, exist_ok=True)
            (secret_sibling / "secret.txt").write_text("do-not-read", encoding="utf-8")

            # 1. Codex workspaceWrite sandbox policy includes both cwd and shared_dir (and NOT runtime)
            pol = _LiveCodexAppServerProcess._build_turn_sandbox_policy(
                "workspace-write",
                str(data_dir),
                extra_writable_roots=[str(shared_dir)],
            )
            self.assertEqual(pol["type"], "workspaceWrite")
            self.assertTrue(pol["networkAccess"])
            self.assertEqual(pol["writableRoots"], [str(data_dir), str(shared_dir)])

            # 2. Pure shared_fs operations & strict containment checks
            w1 = shared_write(shared_dir, "handoff/test.md", "hello shared")
            self.assertTrue(w1["written"])
            self.assertEqual(w1["path"], "handoff/test.md")
            w2 = shared_write(shared_dir, "handoff/test.md", "\nline 2", append=True)
            self.assertEqual(w2["mode"], "append")

            r1 = shared_read(shared_dir, "handoff/test.md")
            self.assertEqual(r1["content"], "hello shared\nline 2")
            self.assertFalse(r1["truncated"])

            ls = shared_list(shared_dir, "handoff")
            self.assertEqual(ls["count"], 1)
            self.assertEqual(ls["entries"][0]["path"], "handoff/test.md")

            # Reject traversal, absolute escapes, sensitive filenames, and deleting directories
            for bad in ("../runtime/secret.txt", str(secret_sibling / "secret.txt"), ".env", "config.yaml", "acp_sessions.json"):
                with self.assertRaises(SharedFSError):
                    shared_read(shared_dir, bad)
                with self.assertRaises(SharedFSError):
                    shared_write(shared_dir, bad, "x")
            with self.assertRaises(SharedFSError):
                shared_delete(shared_dir, "handoff")

            d1 = shared_delete(shared_dir, "handoff/test.md")
            self.assertTrue(d1["deleted"])
            self.assertFalse((shared_dir / "handoff" / "test.md").exists())

            # 3. MCP tool wiring on AcpQQBridgeService (enabled when shared_dir is set, absent when empty)
            cfg = AppConfig(
                qq_official=QQOfficialConfig(
                    app_id="a",
                    client_secret="s",
                    inbound_media_dir=str(data_dir / "in"),
                    outbound_media_dir=str(data_dir / "out"),
                ),
                acp_bridge=AcpBridgeConfig(
                    backend="codex",
                    workdir=str(data_dir),
                    prewarm_on_startup=False,
                    mcp_enabled=False,
                    sessions_file=str(secret_sibling / "acp_sessions.json"),
                ),
                arknights=ArknightsConfig(enabled=False, mock_mode=True),
                runtime=RuntimeConfig(
                    data_dir=str(data_dir),
                    shared_dir=str(shared_dir),
                    screenshot_dir=str(data_dir / "shots"),
                    cleanup_enabled=False,
                ),
            )
            svc = AcpQQBridgeService(config=cfg, repo_dir=root)
            try:
                for tname in ("shared_list", "shared_read", "shared_write", "shared_delete"):
                    self.assertIn(tname, svc.registry.list_tool_names())
                self.assertEqual(svc.acp._extra_writable_roots, [str(shared_dir.resolve())])

                ctx = SessionContext(session_id="test")
                wr = await svc.registry.execute("shared_write", {"path": "cross_bot.txt", "content": "from-gemini"}, ctx)
                self.assertFalse(wr.is_error)
                rd = await svc.registry.execute("shared_read", {"path": "cross_bot.txt"}, ctx)
                self.assertFalse(rd.is_error)
                self.assertEqual(rd.output["content"], "from-gemini")
                esc = await svc.registry.execute("shared_read", {"path": "../runtime/secret.txt"}, ctx)
                self.assertTrue(esc.is_error)
                dl = await svc.registry.execute("shared_delete", {"path": "cross_bot.txt"}, ctx)
                self.assertFalse(dl.is_error)
            finally:
                await svc.stop()

    async def test_issue9_expired_attachment_placeholder_on_history_replay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            live_gif = root / "qq_live_whip.gif"
            live_gif.write_bytes(_TINY_GIF89A)
            expired_gif = root / "qq_expired_whip.gif"
            expired_gif.write_bytes(_TINY_GIF89A)

            hub = RoomHub(RoomStore(root / "rooms"), coalesce_window_ms=0, member_reply_probability=0.0)
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G_D")
            hub.register("main", member_id="neko", display_name="Gemini", role="member", group_openid="G_N")

            # Turn 1: image-only message whose file will later be expired & deleted
            hub.ingest(
                "main",
                member_id="dragon",
                text="",
                msg_id="m1",
                group_openid="G_D",
                sender_name="Kanna",
                attachments=[{"filename": "whip.gif", "size_bytes": len(_TINY_GIF89A), "kind": "image", "content_type": "image/gif"}],
                attachment_notes=[f"[用户附带图片文件: {expired_gif}（文件名: whip.gif），请用 read_file 查看图片内容]"],
            )
            j1 = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="dragon", job_id=j1["job_id"], text="看到了")

            # Turn 2: text + image message whose file is ALSO later deleted, plus turn 3 with live file
            hub.ingest(
                "main",
                member_id="dragon",
                text="顺便看下这个",
                msg_id="m2",
                group_openid="G_D",
                sender_name="Kanna",
                attachments=[{"filename": "whip2.gif", "size_bytes": len(_TINY_GIF89A), "kind": "image", "content_type": "image/gif"}],
                attachment_notes=[f"[用户附带图片文件: {expired_gif}（文件名: whip2.gif），请用 read_file 查看图片内容]"],
            )
            j2 = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="dragon", job_id=j2["job_id"], text="也看到了")

            # Simulate 30-day rolling cleanup deleting `expired_gif`, while `live_gif` remains on disk
            expired_gif.unlink()

            hub.ingest(
                "main",
                member_id="dragon",
                text="",
                msg_id="m3",
                group_openid="G_D",
                sender_name="Kanna",
                attachments=[{"filename": "live.gif", "size_bytes": len(_TINY_GIF89A), "kind": "image", "content_type": "image/gif"}],
                attachment_notes=[f"[用户附带图片文件: {live_gif}（文件名: live.gif），请用 read_file 查看图片内容]"],
            )
            j3 = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="dragon", job_id=j3["job_id"], text="新的还在")

            # Gemini (who missed turns 1..3) replays incremental history:
            # expired attachments become safe placeholders (no read_file prompt!), live file stays intact!
            ctx_text, _seq = hub.build_incremental_context("main", "neko")
            gif_len = len(_TINY_GIF89A)
            self.assertIn(f"[历史附件已过期清理: whip.gif（image/gif，{gif_len} B）]", ctx_text)
            self.assertIn(f"顺便看下这个 [历史附件已过期清理: whip2.gif（image/gif，{gif_len} B）]", ctx_text)
            self.assertNotIn(str(expired_gif), ctx_text)
            self.assertIn(str(live_gif), ctx_text)
            hub.shutdown()


if __name__ == "__main__":
    unittest.main()
