from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import httpx

from mochipaw.bot.channel import MessageChannel
from mochipaw.bot.qq_official import (
    GroupPassiveReplyExpiredError,
    OfficialQQMessage,
    QQOfficialBotClient,
    _strip_qq_mention_tags,
)
from mochipaw.bridge.lifecycle import RestartNotice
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
from mochipaw.core.task_manager import TaskRecord, TaskStatus
from mochipaw.core.types import SessionContext
from mochipaw.room import (
    DELEGATE_MARKER,
    NEED_DECISION_MARKER,
    NEED_DECISION_NOTICE,
    SKIP_MARKER,
    RoomClient,
    RoomEvent,
    RoomHTTPServer,
    RoomHub,
    RoomMember,
    RoomStore,
    compute_ingest_fingerprint,
    draw_waiting_order,
    extract_mentioned_member_ids,
    has_delegate_marker,
    has_everyone_mention,
    has_need_decision_marker,
    parse_vote_target,
    plan_turn,
    resolve_user_explicit_mentions,
    strip_delegate_marker,
    strip_need_decision_marker,
    tally_votes,
    utf8_truncate,
    validate_room_id,
)
from tests.qq_bridge_fixtures import MOCK_ACP_BASIC_SCRIPT, _MockQQPlatform

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


class QQGroupStageB1Tests(unittest.IsolatedAsyncioTestCase):
    async def test_group_config_defaults_and_yaml_parsing(self) -> None:
        default_cfg = QQOfficialConfig()
        self.assertFalse(default_cfg.group_enabled)
        self.assertEqual(default_cfg.allowed_group_openids, [])
        self.assertEqual(default_cfg.allowed_group_member_openids, [])
        self.assertEqual(default_cfg.allowed_group_admin_openids, [])
        self.assertFalse(default_cfg.group_require_mention)
        self.assertFalse(default_cfg.group_allow_active_fallback)
        self.assertEqual(default_cfg.group_passive_reply_window_seconds, 3500)
        self.assertEqual(default_cfg.passive_reply_window_seconds, 3500)
        self.assertFalse(RoomConfig().allow_active_fallback)

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.yaml"
            cfg_path.write_text(
                "\n".join(
                    [
                        "qq_official:",
                        "  app_id: '10001'",
                        "  client_secret: 'sec'",
                        "  group_enabled: 'true'",
                        "  allowed_group_openids: [' G1 ', '', 'G2']",
                        "  allowed_group_member_openids: null",
                        "  allowed_group_admin_openids: ['M_ADMIN']",
                        "  group_require_mention: 'yes'",
                        "  group_allow_active_fallback: 'false'",
                        "  group_passive_reply_window_seconds: '240'",
                    ]
                ),
                encoding="utf-8",
            )
            loaded = load_config(cfg_path, dotenv_path=None)
            q = loaded.qq_official
            self.assertTrue(q.group_enabled)
            self.assertEqual(q.allowed_group_openids, ["G1", "G2"])
            self.assertEqual(q.allowed_group_member_openids, [])
            self.assertEqual(q.allowed_group_admin_openids, ["M_ADMIN"])
            self.assertTrue(q.group_require_mention)
            self.assertFalse(q.group_allow_active_fallback)
            self.assertEqual(q.group_passive_reply_window_seconds, 240)

    def test_strip_qq_mention_tags(self) -> None:
        self.assertEqual(_strip_qq_mention_tags("  <@!BOT_1>  /status "), "/status")
        self.assertEqual(_strip_qq_mention_tags("<@BOT_1> <@!OTHER> 晚上好"), "晚上好")
        self.assertEqual(_strip_qq_mention_tags("普通消息 <@!OTHER> 保留"), "普通消息 <@!OTHER> 保留")

    async def test_group_dispatch_filtering_dedup_mentions_and_whitelists(self) -> None:
        received: list[OfficialQQMessage] = []

        async def _on_msg(msg: OfficialQQMessage) -> None:
            received.append(msg)

        # Disabled by default -> group events dropped
        client_off = QQOfficialBotClient(QQOfficialConfig(group_enabled=False), on_message=_on_msg)
        self.assertIsInstance(client_off, MessageChannel)
        await client_off._handle_dispatch(
            "GROUP_MESSAGE_CREATE",
            {"id": "gm0", "group_openid": "G1", "content": "hi", "author": {"member_openid": "M1"}},
        )
        await asyncio.sleep(0.02)
        self.assertEqual(received, [])

        # Enabled with group & member whitelists
        cfg = QQOfficialConfig(
            group_enabled=True,
            allowed_group_openids=["G1"],
            allowed_group_member_openids=["M1"],
            group_require_mention=False,
        )
        client = QQOfficialBotClient(cfg, on_message=_on_msg)
        await client._handle_dispatch("READY", {"session_id": "s1", "user": {"id": "BOT_ID_1", "username": "MochiBot"}})
        self.assertEqual(client._bot_user_id, "BOT_ID_1")
        self.assertEqual(client._bot_username, "MochiBot")

        # Bot-authored message dropped
        await client._handle_dispatch(
            "GROUP_MESSAGE_CREATE",
            {"id": "g_bot", "group_openid": "G1", "content": "echo", "author": {"member_openid": "M1", "bot": True}},
        )
        # Unauthorized group & member dropped
        await client._handle_dispatch(
            "GROUP_MESSAGE_CREATE",
            {"id": "g_bad_grp", "group_openid": "G_OTHER", "content": "hi", "author": {"member_openid": "M1"}},
        )
        await client._handle_dispatch(
            "GROUP_MESSAGE_CREATE",
            {"id": "g_bad_mem", "group_openid": "G1", "content": "hi", "author": {"member_openid": "M_OTHER"}},
        )
        # Valid full group message without @
        await client._handle_dispatch(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "g_m1",
                "group_openid": "G1",
                "content": "  大家晚上好  ",
                "timestamp": "2026-12-16T18:30:00+08:00",
                "author": {
                    "member_openid": "M1",
                    "member_nickname": "Elaine",
                    "member_role": "owner",
                    "bot": False,
                },
            },
            event_id="evt_1",
        )
        # Duplicate push via GROUP_AT_MESSAGE_CREATE with same msg_id -> ignored
        await client._handle_dispatch(
            "GROUP_AT_MESSAGE_CREATE",
            {
                "id": "g_m1",
                "group_openid": "G1",
                "content": "<@!BOT_ID_1> 大家晚上好",
                "author": {"member_openid": "M1"},
            },
        )
        # Full group message mentioning this bot via tag + mentions array
        await client._handle_dispatch(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "g_m2",
                "group_openid": "G1",
                "content": "<@!BOT_ID_1> /status",
                "mentions": [{"id": "BOT_ID_1", "username": "MochiBot", "bot": True}],
                "author": {"member_openid": "M1", "username": "Elaine"},
            },
        )
        await asyncio.sleep(0.05)

        self.assertEqual(len(received), 2)
        m1, m2 = received
        self.assertEqual((m1.chat_type, m1.group_openid, m1.user_openid), ("group", "G1", "M1"))
        self.assertEqual(m1.text, "大家晚上好")
        self.assertEqual(m1.raw_text, "  大家晚上好  ")
        self.assertEqual(m1.sender_name, "Elaine")
        self.assertEqual(m1.sender_role, "owner")
        self.assertEqual(m1.timestamp, "2026-12-16T18:30:00+08:00")
        self.assertFalse(m1.is_mention_me)

        self.assertTrue(m2.is_mention_me)
        self.assertEqual(m2.text, "/status")
        self.assertEqual(len(m2.mentions), 1)
        self.assertEqual(client._last_inbound_msg["group:G1"][0], "g_m2")

    async def test_group_require_mention_does_not_poison_duplicate_at_event(self) -> None:
        received: list[OfficialQQMessage] = []

        async def _on_msg(msg: OfficialQQMessage) -> None:
            received.append(msg)

        client = QQOfficialBotClient(
            QQOfficialConfig(group_enabled=True, allowed_group_openids=["G1"], group_require_mention=True),
            on_message=_on_msg,
        )
        # Suppose GROUP_MESSAGE_CREATE arrives first without mention metadata
        await client._handle_dispatch(
            "GROUP_MESSAGE_CREATE",
            {"id": "g_dup_at", "group_openid": "G1", "content": "帮我看下", "author": {"member_openid": "M1"}},
        )
        # Then GROUP_AT_MESSAGE_CREATE arrives with the exact same msg_id -> must still be accepted
        await client._handle_dispatch(
            "GROUP_AT_MESSAGE_CREATE",
            {"id": "g_dup_at", "group_openid": "G1", "content": "<@!X> 帮我看下", "author": {"member_openid": "M1"}},
        )
        await asyncio.sleep(0.05)
        self.assertEqual(len(received), 1)
        self.assertTrue(received[0].is_mention_me)
        self.assertEqual(received[0].text, "帮我看下")

    async def test_group_outbound_paths_no_stream_and_passive_expiry_guard(self) -> None:
        platform = _MockQQPlatform(allow_stream_messages=True)
        await platform.start()
        base_url = f"http://127.0.0.1:{platform.http_port}"
        try:
            async def _noop(_msg: OfficialQQMessage) -> None:
                pass

            cfg = QQOfficialConfig(
                app_id="app_g",
                client_secret="sec_g",
                api_base_url=base_url,
                token_url=f"{base_url}/app/getAppAccessToken",
                streaming_enabled=True,
                markdown_mode="auto",
                group_enabled=True,
                group_allow_active_fallback=False,
                group_passive_reply_window_seconds=280,
            )
            client = QQOfficialBotClient(cfg, on_message=_noop)
            try:
                client._last_inbound_msg["U1"] = ("c2c_m1", time.monotonic())
                client._last_inbound_msg["group:G1"] = ("grp_m1", time.monotonic())

                # C2C can stream, group cannot
                self.assertTrue(client.can_stream_c2c("U1"))
                self.assertFalse(client.can_stream_c2c("U1", group_openid="G1"))
                self.assertIsNone(client.open_c2c_stream("U1", reply_msg_id="grp_m1", group_openid="G1"))

                # Group text, image, and file hit /v2/groups/G1/... with passive msg_id
                await client.send_c2c_text("M1", "hello group", group_openid="G1")
                self.assertEqual(platform.sent_messages[-1]["path"], "/v2/groups/G1/messages")
                self.assertEqual(platform.sent_messages[-1]["payload"]["msg_id"], "grp_m1")

                await client.send_c2c_image("M1", _TINY_PNG, filename="dot.png", group_openid="G1")
                self.assertEqual(platform.uploaded_files[-1]["path"], "/v2/groups/G1/files")
                self.assertEqual(platform.sent_messages[-1]["path"], "/v2/groups/G1/messages")

                # Local file falls back to direct /v2/groups/G1/files when upload_prepare returns 404
                await client.send_c2c_file("M1", b"hello file", filename="note.txt", group_openid="G1")
                self.assertEqual(platform.uploaded_files[-1]["path"], "/v2/groups/G1/files")
                self.assertEqual(platform.sent_messages[-1]["path"], "/v2/groups/G1/messages")

                # Expire group ticket -> raises without sending active message or uploading image/file
                sent_before = len(platform.sent_messages)
                uploads_before = len(platform.uploaded_files)
                client._last_inbound_msg["group:G1"] = ("grp_m1", time.monotonic() - 400)

                with self.assertRaises(GroupPassiveReplyExpiredError):
                    await client.send_c2c_text("M1", "late", group_openid="G1")
                with self.assertRaises(GroupPassiveReplyExpiredError):
                    await client.send_c2c_image("M1", _TINY_PNG, filename="late.png", group_openid="G1")
                with self.assertRaises(GroupPassiveReplyExpiredError):
                    await client.send_c2c_file("M1", b"late", filename="late.txt", group_openid="G1")
                self.assertEqual(len(platform.sent_messages), sent_before)
                self.assertEqual(len(platform.uploaded_files), uploads_before)

                # Explicit allow_active_fallback=True sends active group message (no msg_id)
                await client.send_c2c_text("M1", "explicit active", group_openid="G1", allow_active_fallback=True)
                self.assertEqual(platform.sent_messages[-1]["path"], "/v2/groups/G1/messages")
                self.assertNotIn("msg_id", platform.sent_messages[-1]["payload"])

                # Server-rejected expired passive msg_id (40054005) does NOT retry as active for group
                platform.fail_passive_once = True
                platform._failed_passive_already = False
                client._last_inbound_msg["group:G1"] = ("grp_m2", time.monotonic())
                sent_before_reject = len(platform.sent_messages)
                with self.assertRaises(GroupPassiveReplyExpiredError):
                    await client.send_c2c_text("M1", "rejected passive", group_openid="G1")
                self.assertEqual(len(platform.sent_messages), sent_before_reject)

                # Native markdown 11253 permission error in group still falls back to passive plain text (no active)
                orig_post_api = client._post_api

                async def _post_api_md_denied(path: str, payload: dict[str, Any]) -> dict[str, Any]:
                    if payload.get("msg_type") == 2:
                        req = httpx.Request("POST", f"{base_url}{path}")
                        resp = httpx.Response(403, text='{"code": 11253, "message": "privilege denied"}', request=req)
                        raise httpx.HTTPStatusError("11253 privilege", request=req, response=resp)
                    return await orig_post_api(path, payload)

                client.set_markdown_mode("auto")
                with mock.patch.object(client, "_post_api", side_effect=_post_api_md_denied):
                    fmt = await client.send_c2c_markdown("M1", "你好 **世界**", reply_msg_id="grp_m2", group_openid="G1")
                self.assertEqual(fmt, "text")
                self.assertEqual(platform.sent_messages[-1]["path"], "/v2/groups/G1/messages")
                self.assertEqual(platform.sent_messages[-1]["payload"]["msg_id"], "grp_m2")
                self.assertEqual(client.native_markdown_supported, False)
            finally:
                await client.close()
        finally:
            await platform.stop()

    async def test_bridge_group_isolation_admin_guard_tools_and_callbacks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            mock_script = root / "mock_acp.py"
            mock_script.write_text(MOCK_ACP_BASIC_SCRIPT, encoding="utf-8")

            platform = _MockQQPlatform(allow_stream_messages=True)
            await platform.start()
            base_url = f"http://127.0.0.1:{platform.http_port}"
            try:
                cfg = AppConfig(
                    qq_official=QQOfficialConfig(
                        app_id="app_b",
                        client_secret="sec_b",
                        api_base_url=base_url,
                        token_url=f"{base_url}/app/getAppAccessToken",
                        allowed_openids=["C2C_ADMIN"],
                        group_enabled=True,
                        allowed_group_openids=["G1"],
                        allowed_group_admin_openids=["GRP_ADMIN"],
                        group_require_mention=False,
                        group_allow_active_fallback=False,
                        markdown_mode="text",
                        streaming_enabled=True,
                        inbound_media_dir=str(data_dir / "inbound"),
                        outbound_media_dir=str(data_dir / "outbox"),
                    ),
                    acp_bridge=AcpBridgeConfig(
                        workdir=str(root),
                        prewarm_on_startup=False,
                        mcp_enabled=False,
                        mcp_port=0,
                        reverse_wakeup_enabled=False,
                        sessions_file=str(data_dir / "acp_sessions.json"),
                    ),
                    arknights=ArknightsConfig(enabled=False, mock_mode=True),
                    runtime=RuntimeConfig(
                        data_dir=str(data_dir),
                        screenshot_dir=str(data_dir / "shots"),
                    ),
                )
                svc = AcpQQBridgeService(
                    config=cfg,
                    acp_command_override=[sys.executable, str(mock_script)],
                    repo_dir=root,
                )
                try:
                    # Legacy _is_admin_openid stays strictly on allowed_openids
                    self.assertTrue(svc._is_admin_openid("C2C_ADMIN"))
                    self.assertFalse(svc._is_admin_openid("GRP_ADMIN"))

                    # Group admin guard blocks C2C_ADMIN (different namespace!) and allows GRP_ADMIN
                    denied_restart = await svc._handle_quick_command(
                        OfficialQQMessage(
                            msg_id="m_r1",
                            user_openid="C2C_ADMIN",
                            text="/restart",
                            chat_type="group",
                            group_openid="G1",
                            is_mention_me=True,
                        )
                    )
                    self.assertIsNotNone(denied_restart)
                    assert denied_restart is not None
                    self.assertIn("allowed_group_admin_openids", denied_restart)

                    denied_update = await svc._handle_quick_command(
                        OfficialQQMessage(
                            msg_id="m_u1",
                            user_openid="C2C_ADMIN",
                            text="/update",
                            chat_type="group",
                            group_openid="G1",
                            is_mention_me=True,
                        )
                    )
                    self.assertIsNotNone(denied_update)
                    assert denied_update is not None
                    self.assertIn("allowed_group_admin_openids", denied_update)

                    # Unmentioned non-slash Chinese alias is ignored in group chat, while @ or /status works
                    casual = await svc._handle_quick_command(
                        OfficialQQMessage(
                            msg_id="m_c1",
                            user_openid="M1",
                            text="状态 不太好",
                            chat_type="group",
                            group_openid="G1",
                            is_mention_me=False,
                        )
                    )
                    self.assertIsNone(casual)

                    slash_status = await svc._handle_quick_command(
                        OfficialQQMessage(
                            msg_id="m_s1",
                            user_openid="M1",
                            text="/status detail",
                            chat_type="group",
                            group_openid="G1",
                            is_mention_me=False,
                        )
                    )
                    self.assertIsNotNone(slash_status)
                    assert slash_status is not None
                    self.assertIn("group:G1", slash_status)
                    self.assertIn("群聊不支持", slash_status)

                    # Session isolation: C2C turn vs group turn use distinct session keys & no stream for group
                    assert isinstance(svc.channel, QQOfficialBotClient)
                    svc.channel._last_inbound_msg["C2C_ADMIN"] = ("c_m1", time.monotonic())
                    svc.channel._last_inbound_msg["group:G1"] = ("g_m1", time.monotonic())

                    seen_session_keys: list[str] = []
                    orig_ask = svc.acp.ask

                    async def _spy_ask(session_key: str, prompt: str, **kwargs: Any) -> Any:
                        seen_session_keys.append(session_key)
                        return await orig_ask(session_key, prompt, **kwargs)

                    with mock.patch.object(svc.acp, "ask", side_effect=_spy_ask):
                        await svc.handle_inbound_message(
                            OfficialQQMessage(msg_id="c_m1", user_openid="C2C_ADMIN", text="私聊你好", chat_type="c2c")
                        )
                        await svc.handle_inbound_message(
                            OfficialQQMessage(
                                msg_id="g_m1",
                                user_openid="C2C_ADMIN",
                                text="群聊你好",
                                chat_type="group",
                                group_openid="G1",
                            )
                        )
                    self.assertEqual(seen_session_keys, ["C2C_ADMIN", "group:G1"])
                    self.assertEqual(platform.sent_messages[-1]["path"], "/v2/groups/G1/messages")
                    self.assertEqual(platform.sent_messages[-1]["payload"]["msg_id"], "g_m1")
                    self.assertEqual(platform.stream_frames, [])

                    # Tools (qq_send_image & qq_send_file) route to the active group
                    shot = data_dir / "shots" / "s.png"
                    shot.write_bytes(_TINY_PNG)
                    doc = data_dir / "outbox" / "report.txt"
                    doc.write_text("hello", encoding="utf-8")
                    ctx = SessionContext(session_id="mcp:acp-qq")

                    img_res = await svc._tool_qq_send_image({"image_path": str(shot)}, ctx)
                    self.assertFalse(img_res.is_error, img_res.output)
                    self.assertEqual(img_res.output.get("group_openid"), "G1")
                    self.assertEqual(platform.uploaded_files[-1]["path"], "/v2/groups/G1/files")

                    file_res = await svc._tool_qq_send_file({"file_path": str(doc)}, ctx)
                    self.assertFalse(file_res.is_error, file_res.output)
                    self.assertEqual(file_res.output.get("group_openid"), "G1")
                    self.assertEqual(platform.uploaded_files[-1]["path"], "/v2/groups/G1/files")

                    # Background task direct fallback routes back to group:G1
                    rec = TaskRecord(
                        task_id="t_grp",
                        name="group-job",
                        session_id="s1",
                        status=TaskStatus.SUCCEEDED,
                        result_summary="done in group",
                        metadata={"qq_openid": "M1", "qq_group_openid": "G1", "qq_session_key": "group:G1"},
                    )
                    await svc._on_background_task_finished(rec, awaited_by_waiter=False)
                    self.assertEqual(platform.sent_messages[-1]["path"], "/v2/groups/G1/messages")
                    self.assertIn("done in group", platform.sent_messages[-1]["payload"]["content"])

                    # A subsequent C2C message resets _last_active_group_openid to None
                    await svc.handle_inbound_message(
                        OfficialQQMessage(msg_id="c_m2", user_openid="C2C_ADMIN", text="/status", chat_type="c2c")
                    )
                    self.assertIsNone(svc._last_active_group_openid)
                    self.assertEqual(platform.sent_messages[-1]["path"], "/v2/users/C2C_ADMIN/messages")

                    # Group admin can trigger /restart and RestartNotice keeps group_openid
                    allowed_restart = await svc._handle_quick_command(
                        OfficialQQMessage(
                            msg_id="m_r2",
                            user_openid="GRP_ADMIN",
                            text="/restart",
                            chat_type="group",
                            group_openid="G1",
                            is_mention_me=True,
                        )
                    )
                    self.assertIsNotNone(allowed_restart)
                    assert allowed_restart is not None
                    self.assertIn("正在重启", allowed_restart)
                    notice_raw = json.loads((data_dir / "restart_notice.json").read_text(encoding="utf-8"))
                    notice = RestartNotice.from_dict(notice_raw)
                    self.assertEqual(notice.group_openid, "G1")
                    self.assertEqual(notice.openid, "GRP_ADMIN")
                finally:
                    await svc.stop()
            finally:
                await platform.stop()


class RoomStageB2Tests(unittest.IsolatedAsyncioTestCase):
    def test_room_config_defaults_and_validation(self) -> None:
        cfg = RoomConfig()
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.hub_url, "http://127.0.0.1:8770")
        self.assertEqual(cfg.role, "member")
        self.assertEqual(cfg.relay_mode, "summary")
        self.assertEqual(cfg.context_max_bytes, 12288)
        self.assertEqual(cfg.coalesce_window_ms, 450)
        self.assertAlmostEqual(cfg.member_reply_probability, 0.5)
        self.assertEqual(cfg.max_delegation_rounds, 3)
        self.assertEqual(cfg.max_delegation_hard_cap, 12)
        self.assertEqual(cfg.port, 8770)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.yaml"
            p.write_text(
                "\n".join(
                    [
                        "room:",
                        "  enabled: 'true'",
                        "  hub_url: 'http://127.0.0.1:9770'",
                        "  token: 'tok123'",
                        "  member_id: 'neko'",
                        "  display_name: '哈基米猫娘'",
                        "  role: 'LEAD'",
                        "  aliases: ['猫娘', 'Gemini']",
                        "  group_bindings:",
                        "    G1: 'main_room'",
                        "  relay_mode: 'relay'",
                        "  member_reply_probability: 0.75",
                    ]
                ),
                encoding="utf-8",
            )
            loaded = load_config(p, dotenv_path=None)
            r = loaded.room
            self.assertTrue(r.enabled)
            self.assertEqual(r.role, "lead")
            self.assertEqual(r.relay_mode, "relay")
            self.assertEqual(r.aliases, ["猫娘", "Gemini"])
            self.assertEqual(r.group_bindings, {"G1": "main_room"})
            self.assertAlmostEqual(r.member_reply_probability, 0.75)

            bad = Path(td) / "bad.yaml"
            bad.write_text("room:\n  member_reply_probability: 1.5\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(bad, dotenv_path=None)

    def test_room_store_jsonl_recovery_validation_and_lead_changed(self) -> None:
        for bad in ("", "../evil", "a/b", "bad room", "x" * 65):
            with self.assertRaises(ValueError):
                validate_room_id(bad)

        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            e1 = store.append("r1", RoomEvent(room_id="r1", kind="user", speaker_id="u1", speaker_name="U", role="user", text="hi"))
            e2 = store.append(
                "r1",
                RoomEvent(
                    room_id="r1",
                    kind="lead_changed",
                    speaker_id="system",
                    speaker_name="系统",
                    role="system",
                    text="大肥鱼当选",
                    meta={"new_lead_id": "fish", "new_lead_name": "大肥鱼"},
                ),
            )
            self.assertEqual((e1.seq, e2.seq), (1, 2))
            self.assertEqual(store.current_lead_id("r1"), "fish")

            # Inject a truncated/corrupt trailing line and reload in a fresh RoomStore
            with store.room_path("r1").open("a", encoding="utf-8") as fh:
                fh.write("{corrupt json\n")

            reloaded = RoomStore(td)
            self.assertEqual(reloaded.next_seq("r1"), 3)
            self.assertEqual(reloaded.count("r1"), 2)
            self.assertEqual(reloaded.current_lead_id("r1"), "fish")
            self.assertEqual([e.seq for e in reloaded.since("r1", 1)], [2])
            self.assertEqual([e.seq for e in reloaded.tail("r1", 1)], [2])
            self.assertEqual(reloaded.list_rooms(), ["r1"])

    async def test_room_hub_soft_dedup_lead_override_and_incremental_context(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(store, context_max_bytes=260, dedup_window_seconds=4.0, coalesce_window_ms=0)
            hub.register("r1", member_id="neko", display_name="猫娘", role="lead", group_openid="G_NEKO")
            hub.register("r1", member_id="dragon", display_name="白龙娘", role="member", group_openid="G_DRAGON")
            self.assertEqual(hub.resolve_lead_id("r1"), "neko")

            # Cross-bot soft dedup within 4s
            r1 = hub.ingest("r1", member_id="neko", text="今晚  吃火锅", msg_id="mn1", group_openid="G_NEKO", sender_name="E", now_monotonic=100.0)
            r2 = hub.ingest("r1", member_id="dragon", text="今晚 吃火锅", msg_id="md1", group_openid="G_DRAGON", sender_name="E", is_mention_me=True, now_monotonic=101.5)
            self.assertFalse(r1["merged"])
            self.assertTrue(r2["merged"])
            self.assertEqual(r1["turn_id"], r2["turn_id"])
            self.assertEqual(store.count("r1"), 1)
            turn = hub._state("r1").turns[r1["turn_id"]]
            self.assertEqual(set(turn.tickets.keys()), {"neko", "dragon"})
            self.assertIn("dragon", turn.explicit_mention_ids)

            # Same member_id + same msg_id -> idempotent retry
            r_dup = hub.ingest("r1", member_id="neko", text="今晚 吃火锅", msg_id="mn1", now_monotonic=102.0)
            self.assertTrue(r_dup["merged"])
            self.assertEqual(store.count("r1"), 1)

            # Same member_id + DIFFERENT msg_id -> MUST NOT soft-dedup merge (records distinct event #2)
            r_again = hub.ingest("r1", member_id="neko", text="今晚 吃火锅", msg_id="mn2", now_monotonic=102.5)
            self.assertFalse(r_again["merged"])
            self.assertNotEqual(r_again["seq"], r1["seq"])
            self.assertTrue(r_again.get("supplemented"))
            self.assertEqual(store.count("r1"), 2)

            # Attachment-only fingerprint dedup across distinct bots
            self.assertEqual(
                compute_ingest_fingerprint("", [{"filename": "Plan.PDF", "size_bytes": 42}]),
                compute_ingest_fingerprint("  ", [{"filename": "plan.pdf", "size": 42}]),
            )
            a1 = hub.ingest("r1", member_id="neko", text="", attachments=[{"filename": "a.png", "size_bytes": 99}], msg_id="ma1", now_monotonic=110.0)
            a2 = hub.ingest("r1", member_id="dragon", text="", attachments=[{"filename": "a.png", "size_bytes": 99}], msg_id="ma2", now_monotonic=111.0)
            self.assertTrue(a2["merged"])
            self.assertEqual(a1["turn_id"], a2["turn_id"])

            # lead_changed overrides config role when online; falls back when offline
            store.append("r1", RoomEvent(room_id="r1", kind="lead_changed", speaker_id="sys", speaker_name="系统", role="system", text="换届", meta={"new_lead_id": "dragon"}))
            self.assertEqual(hub.resolve_lead_id("r1"), "dragon")
            hub.unregister("r1", member_id="dragon")
            self.assertEqual(hub.resolve_lead_id("r1"), "neko")
            hub.register("r1", member_id="dragon", display_name="白龙娘", role="member", last_seen_seq=0)
            self.assertEqual(hub.resolve_lead_id("r1"), "dragon")

            # Incremental context filters self / internal / silent and respects UTF-8 byte cap
            base_seq = store.last_seq("r1")
            hub._state("r1").members["dragon"].last_seen_seq = base_seq
            store.append("r1", RoomEvent(room_id="r1", kind="reply", speaker_id="dragon", speaker_name="白龙娘", role="member", text="我自己说的"))
            store.append("r1", RoomEvent(room_id="r1", kind="reply", speaker_id="neko", speaker_name="猫娘", role="lead", text="[[SKIP]]", meta={"silent": True}))
            store.append("r1", RoomEvent(room_id="r1", kind="notice", speaker_id="neko", speaker_name="猫娘", role="system", text="内部错误", meta={"internal": True}))
            store.append("r1", RoomEvent(room_id="r1", kind="reply", speaker_id="neko", speaker_name="猫娘", role="lead", text="超长刷屏" * 80))
            store.append("r1", RoomEvent(room_id="r1", kind="reply", speaker_id="neko", speaker_name="猫娘", role="lead", text="最新短句！"))

            ctx, upto = hub.build_incremental_context("r1", "dragon")
            self.assertEqual(upto, store.last_seq("r1"))
            self.assertNotIn("我自己说的", ctx)
            self.assertNotIn("[[SKIP]]", ctx)
            self.assertNotIn("内部错误", ctx)
            self.assertIn("最新短句！", ctx)
            self.assertLessEqual(len(ctx.encode("utf-8")), 260)
            self.assertLessEqual(len(utf8_truncate("你好世界", 7).encode("utf-8")), 7)

    async def test_room_http_server_auth_long_poll_and_bridge_integration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            mock_script = root / "mock_acp.py"
            mock_script.write_text(MOCK_ACP_BASIC_SCRIPT, encoding="utf-8")

            store = RoomStore(data_dir / "rooms")
            hub = RoomHub(store, coalesce_window_ms=0)
            server = RoomHTTPServer(hub, host="127.0.0.1", port=0, auth_token="secret-room-tok")
            await server.start()
            hub_url = f"http://127.0.0.1:{server.bound_port}"

            platform = _MockQQPlatform()
            await platform.start()
            qq_base = f"http://127.0.0.1:{platform.http_port}"

            bad_client = RoomClient(hub_url, token="wrong")
            try:
                # /healthz works without valid auth; /status requires valid Bearer token
                hz = await bad_client.healthz()
                self.assertEqual(hz["status"], "ok")
                with self.assertRaises(httpx.HTTPStatusError) as cm:
                    await bad_client.status("main")
                self.assertEqual(cm.exception.response.status_code, 401)

                # Invalid room_id returns 400
                raw_http = httpx.AsyncClient(base_url=hub_url, headers={"Authorization": "Bearer secret-room-tok"}, trust_env=False)
                try:
                    resp_bad = await raw_http.get("/v1/rooms/bad%20id/status")
                    self.assertEqual(resp_bad.status_code, 400)
                finally:
                    await raw_http.aclose()

                cfg = AppConfig(
                    qq_official=QQOfficialConfig(
                        app_id="app_neko",
                        client_secret="sec_neko",
                        api_base_url=qq_base,
                        token_url=f"{qq_base}/app/getAppAccessToken",
                        group_enabled=True,
                        markdown_mode="text",
                        streaming_enabled=False,
                        inbound_media_dir=str(data_dir / "inbound"),
                        outbound_media_dir=str(data_dir / "outbox"),
                    ),
                    acp_bridge=AcpBridgeConfig(
                        workdir=str(root),
                        prewarm_on_startup=False,
                        mcp_enabled=False,
                        mcp_port=0,
                        sessions_file=str(data_dir / "acp_sessions.json"),
                    ),
                    arknights=ArknightsConfig(enabled=False, mock_mode=True),
                    runtime=RuntimeConfig(data_dir=str(data_dir), screenshot_dir=str(data_dir / "shots")),
                    room=RoomConfig(
                        enabled=True,
                        hub_url=hub_url,
                        token="secret-room-tok",
                        member_id="neko",
                        display_name="哈基米猫娘",
                        role="lead",
                        group_bindings={"G_NEKO": "main"},
                    ),
                )
                svc = AcpQQBridgeService(
                    config=cfg,
                    acp_command_override=[sys.executable, str(mock_script)],
                    repo_dir=root,
                )
                # Ensure trust_env=False on RoomClient
                rc = svc._ensure_room_client()
                assert rc is not None
                self.assertFalse(rc._client()._trust_env)

                # Start poll loop without opening a real WS gateway reconnect loop
                with mock.patch.object(svc.channel, "start_background"):
                    await svc.start()
                try:
                    # Wait for registration
                    for _ in range(40):
                        st = await rc.status("main")
                        if any(m["member_id"] == "neko" and m["online"] for m in st["members"]):
                            break
                        await asyncio.sleep(0.05)
                    self.assertEqual(hub.resolve_lead_id("main"), "neko")

                    # Unmentioned per-bot /model command is ignored and NOT ingested into room
                    await svc.handle_inbound_message(
                        OfficialQQMessage(
                            msg_id="m_other_cmd",
                            user_openid="M1",
                            text="/model",
                            chat_type="group",
                            group_openid="G_NEKO",
                            is_mention_me=False,
                        )
                    )
                    self.assertEqual(store.count("main"), 0)

                    # Send normal group message -> ingested -> polled -> ACP replies -> sent to /v2/groups/G_NEKO/messages
                    await svc.handle_inbound_message(
                        OfficialQQMessage(
                            msg_id="m_hi_1",
                            user_openid="M1",
                            sender_name="Elaine",
                            text="猫娘晚上好",
                            chat_type="group",
                            group_openid="G_NEKO",
                            is_mention_me=False,
                        )
                    )
                    for _ in range(80):
                        if any(m["payload"].get("msg_id") == "m_hi_1" for m in platform.sent_messages):
                            break
                        await asyncio.sleep(0.05)

                    delivered = [m for m in platform.sent_messages if m["payload"].get("msg_id") == "m_hi_1"]
                    self.assertEqual(len(delivered), 1)
                    self.assertEqual(delivered[0]["path"], "/v2/groups/G_NEKO/messages")
                    self.assertIn("猫娘晚上好", delivered[0]["payload"]["content"])

                    # Session key is isolated as room:main
                    self.assertIsNotNone(svc.acp.get_conversation_id("room:main"))
                    self.assertIsNone(svc.acp.get_conversation_id("group:G_NEKO"))

                    # /room status & /room tail work
                    st_txt = await svc._handle_quick_command(
                        OfficialQQMessage(msg_id="m_rs", user_openid="M1", text="/room status", chat_type="group", group_openid="G_NEKO", is_mention_me=True)
                    )
                    assert st_txt is not None
                    self.assertIn("共享房间：main", st_txt)
                    self.assertIn("哈基米猫娘", st_txt)

                    tail_txt = await svc._handle_quick_command(
                        OfficialQQMessage(msg_id="m_rt", user_openid="M1", text="/room tail 5", chat_type="group", group_openid="G_NEKO", is_mention_me=True)
                    )
                    assert tail_txt is not None
                    self.assertIn("猫娘晚上好", tail_txt)

                    # /v1/rooms/main/control stop clears queued jobs cleanly
                    ctrl = await rc.control("main", "stop", member_id="neko")
                    self.assertTrue(ctrl["ok"])
                finally:
                    await svc.stop()

                # Clean unregister on stop
                st_after = hub.status("main")
                neko_info = next(m for m in st_after["members"] if m["member_id"] == "neko")
                self.assertFalse(neko_info["online"])
            finally:
                await bad_client.close()
                await platform.stop()
                await server.stop()


class RoomStageB3Tests(unittest.IsolatedAsyncioTestCase):
    def test_draw_waiting_order_uniformity_and_large_n(self) -> None:
        self.assertEqual(draw_waiting_order([]), [])
        self.assertEqual([draw_waiting_order(["B"], draw=lambda _t, r=r: r) for r in range(2)], [[], ["B"]])
        outcomes_2 = [tuple(draw_waiting_order(["B", "D"], draw=lambda _t, r=r: r)) for r in range(5)]
        self.assertEqual(len(set(outcomes_2)), 5)
        self.assertEqual(outcomes_2[0], ())

        outcomes_3 = [tuple(draw_waiting_order(["B", "D", "F"], draw=lambda _t, r=r: r)) for r in range(16)]
        self.assertEqual(len(set(outcomes_3)), 16)

        large = [f"r{i}" for i in range(64)]
        self.assertEqual(draw_waiting_order(large, draw=lambda total: total - 1), list(reversed(large)))

    def test_plan_turn_two_stage_draw_no_lead_rescue_and_explicit_mentions(self) -> None:
        # With lead and reply_probability=0.0 -> only lead wakes up and is guaranteed
        p0 = plan_turn(["neko", "dragon", "fish"], lead_id="neko", reply_probability=0.0)
        self.assertTrue(p0.is_public)
        self.assertEqual(p0.immediate_ids, ["neko"])
        self.assertEqual(p0.waiting_ids, [])
        self.assertEqual(p0.skipped_by_draw, ["dragon", "fish"])
        self.assertEqual(p0.guaranteed_member_id, "neko")

        # 50/50 flips keep only dragon and put it in waiting behind neko
        flips = iter([True, False])
        p1 = plan_turn(
            ["neko", "dragon", "fish"],
            lead_id="neko",
            reply_probability=0.5,
            coin_flip=lambda _p: next(flips),
            draw_order=lambda ids: list(ids),
        )
        self.assertEqual(p1.selected_members, ["dragon"])
        self.assertEqual(p1.skipped_by_draw, ["fish"])
        self.assertEqual(p1.immediate_ids, ["neko"])
        self.assertEqual(p1.waiting_ids, ["dragon"])
        self.assertEqual(p1.predecessors, {"dragon": "neko"})

        # Both win, waiting=[fish] -> dragon is immediate, fish waits on neko (not dragon)
        p2 = plan_turn(
            ["neko", "dragon", "fish"],
            lead_id="neko",
            reply_probability=1.0,
            draw_order=lambda _ids: ["fish"],
        )
        self.assertEqual(p2.immediate_ids, ["neko", "dragon"])
        self.assertEqual(p2.waiting_ids, ["fish"])
        self.assertEqual(p2.predecessors, {"fish": "neko"})

        # No lead + all eliminated -> rescue exactly 1 member as guaranteed; waiting[0] has predecessor None
        p_nolead = plan_turn(
            ["dragon", "fish"],
            lead_id=None,
            reply_probability=0.0,
            pick_one=lambda items: items[1],
            draw_order=lambda ids: list(ids),
        )
        self.assertEqual(p_nolead.selected_members, ["fish"])
        self.assertEqual(p_nolead.skipped_by_draw, ["dragon"])
        self.assertEqual(p_nolead.guaranteed_member_id, "fish")
        self.assertEqual(p_nolead.predecessors, {"fish": None})

        # Explicit @ bypasses coin flip & waiting draw completely
        called = False

        def _should_not_draw(_ids: Any) -> list[str]:
            nonlocal called
            called = True
            return []

        p_exp = plan_turn(["neko", "dragon", "fish"], lead_id="neko", explicit_mention_ids=["fish"], draw_order=_should_not_draw)
        self.assertFalse(called)
        self.assertFalse(p_exp.is_public)
        self.assertEqual(p_exp.immediate_ids, ["fish"])
        self.assertEqual(p_exp.waiting_ids, [])

    def test_markdown_safe_valves_and_mentions(self) -> None:
        members = [
            RoomMember(member_id="neko", display_name="哈基米猫娘", role="lead", aliases=["猫娘"]),
            RoomMember(member_id="dragon", display_name="GPT 小姐", aliases=["白龙娘"]),
            RoomMember(member_id="fish", display_name="大肥鱼", aliases=["DSH"]),
        ]
        code_only = (
            f"示例：`{NEED_DECISION_MARKER}` 和 `@白龙娘`\n"
            f"```text\n{NEED_DECISION_MARKER}\n@「大肥鱼」\n```\n"
            f"链接 [点这里](https://example.com/@白龙娘/{NEED_DECISION_MARKER}) 邮箱 foo@neko.com @nekochan"
        )
        self.assertFalse(has_need_decision_marker(code_only))
        self.assertEqual(extract_mentioned_member_ids(code_only, members), [])

        mixed = f"说明里提到 `{NEED_DECISION_MARKER}`，请拍板：\n{NEED_DECISION_MARKER}\n"
        self.assertTrue(has_need_decision_marker(mixed))
        stripped = strip_need_decision_marker(mixed)
        self.assertIn(f"`{NEED_DECISION_MARKER}`", stripped)
        self.assertFalse(has_need_decision_marker(stripped))

        self.assertEqual(
            extract_mentioned_member_ids("请 @「白龙娘」 查日志，再叫 @大肥鱼 复核，别叫 @猫娘", members, exclude_member_id="neko"),
            ["dragon", "fish"],
        )

    async def test_coalesce_lead_first_gate_waiting_chain_and_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(
                store,
                coalesce_window_ms=80,
                member_reply_probability=1.0,
                lead_release_grace_seconds=0.0,
                draw_order=lambda _ids: ["fish"],  # dragon immediate, fish waits on neko
            )
            hub.register("r1", member_id="neko", display_name="猫娘", role="lead", group_openid="G_N")
            hub.register("r1", member_id="dragon", display_name="白龙娘", role="member", group_openid="G_D")
            hub.register("r1", member_id="fish", display_name="大肥鱼", role="member", group_openid="G_F")

            # Three bots ingest the same message inside the 80ms coalesce window
            hub.ingest("r1", member_id="neko", text="今晚吃啥", msg_id="mn", group_openid="G_N", sender_name="E")
            await asyncio.sleep(0.02)
            hub.ingest("r1", member_id="dragon", text="今晚吃啥", msg_id="md", group_openid="G_D", sender_name="E")
            hub.ingest("r1", member_id="fish", text="今晚吃啥", msg_id="mf", group_openid="G_F", sender_name="E")

            # Not yet dispatched before coalesce finishes
            self.assertEqual(await hub.poll("r1", member_id="neko", timeout=0.0), [])
            await asyncio.sleep(0.1)

            neko_jobs = await hub.poll("r1", member_id="neko", timeout=0.0)
            dragon_jobs = await hub.poll("r1", member_id="dragon", timeout=0.0)
            fish_jobs = await hub.poll("r1", member_id="fish", timeout=0.0)
            self.assertEqual(len(neko_jobs), 1)
            self.assertFalse(neko_jobs[0]["may_skip"])
            self.assertEqual(len(dragon_jobs), 1)
            self.assertTrue(dragon_jobs[0]["may_skip"])
            self.assertEqual(fish_jobs, [])

            # dragon finishes FIRST -> held by lead-first release gate until neko replies
            order: list[str] = []

            async def _dragon_reply() -> dict[str, Any]:
                res = await hub.submit_reply("r1", member_id="dragon", job_id=dragon_jobs[0]["job_id"], text="本龙想吃烤肉")
                order.append("dragon")
                return res

            d_task = asyncio.create_task(_dragon_reply())
            await asyncio.sleep(0.05)
            self.assertFalse(d_task.done())

            n_res = await hub.submit_reply("r1", member_id="neko", job_id=neko_jobs[0]["job_id"], text="火锅吧喵！")
            order.append("neko")
            d_res = await d_task
            self.assertEqual(order, ["neko", "dragon"])
            self.assertTrue(n_res["should_send"])
            self.assertTrue(d_res["should_send"])
            self.assertEqual(n_res["reply_msg_id"], "mn")
            self.assertEqual(d_res["reply_msg_id"], "md")

            # Now fish wakes up and sees neko's reply in incremental context; responds [[SKIP]]
            fish_jobs = await hub.poll("r1", member_id="fish", timeout=0.0)
            self.assertEqual(len(fish_jobs), 1)
            self.assertIn("火锅吧喵！", fish_jobs[0]["context_text"])
            f_res = await hub.submit_reply("r1", member_id="fish", job_id=fish_jobs[0]["job_id"], text=f"  {SKIP_MARKER}  ")
            self.assertTrue(f_res["silent"])
            self.assertFalse(f_res["should_send"])
            self.assertEqual(f_res["delivery_mode"], "skipped")

            # Next turn: lead outputting literal [[SKIP]] is NOT swallowed (guaranteed)
            hub.ingest("r1", member_id="neko", text="第二句", msg_id="mn2", group_openid="G_N", sender_name="E")
            await asyncio.sleep(0.1)
            nj2 = await hub.poll("r1", member_id="neko", timeout=0.0)
            n_res2 = await hub.submit_reply("r1", member_id="neko", job_id=nj2[0]["job_id"], text=SKIP_MARKER)
            self.assertTrue(n_res2["should_send"])
            self.assertNotIn(SKIP_MARKER, nj2[0]["context_text"])
            hub.shutdown()

    async def test_delegation_takeover_wake_eliminated_and_need_decision_pause(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            # dragon wins coin flip & enters waiting; fish is eliminated by coin flip
            flips = iter([True, False])
            hub = RoomHub(
                store,
                coalesce_window_ms=0,
                member_reply_probability=0.5,
                coin_flip=lambda _p: next(flips),
                draw_order=lambda ids: list(ids),
            )
            hub.register("r1", member_id="neko", display_name="猫娘", role="lead", group_openid="G_N")
            hub.register("r1", member_id="dragon", display_name="白龙娘", role="member", group_openid="G_D")
            hub.register("r1", member_id="fish", display_name="大肥鱼", role="member", group_openid="G_F")

            hub.ingest("r1", member_id="neko", text="排查一下", msg_id="mn", group_openid="G_N", sender_name="E")
            hub.ingest("r1", member_id="dragon", text="排查一下", msg_id="md", group_openid="G_D", sender_name="E")
            hub.ingest("r1", member_id="fish", text="排查一下", msg_id="mf", group_openid="G_F", sender_name="E")

            nj = (await hub.poll("r1", member_id="neko", timeout=0.0))[0]
            # Lead formally delegates with [[DELEGATE]] to queued dragon (takeover) AND eliminated fish (force wake)
            n_del = await hub.submit_reply(
                "r1",
                member_id="neko",
                job_id=nj["job_id"],
                text=f"请 @「白龙娘」 查日志，请 @大肥鱼 复核配置\n{DELEGATE_MARKER}",
            )
            self.assertNotIn(DELEGATE_MARKER, n_del["send_text"])

            dj = await hub.poll("r1", member_id="dragon", timeout=0.0)
            fj = await hub.poll("r1", member_id="fish", timeout=0.0)
            self.assertEqual(len(dj), 1)
            self.assertEqual(dj[0]["kind"], "assign")
            self.assertEqual(dj[0]["delegation_round"], 1)
            self.assertFalse(dj[0]["may_skip"])
            self.assertEqual(len(fj), 1)
            self.assertEqual(fj[0]["kind"], "assign")

            # No duplicate public slot queued for dragon
            self.assertEqual(await hub.poll("r1", member_id="dragon", timeout=0.0), [])

            # Non-lead @mention does NOT trigger delegation; [[NEED_USER_DECISION]] pauses automatic report to lead
            f_res = await hub.submit_reply(
                "r1",
                member_id="fish",
                job_id=fj[0]["job_id"],
                text=f"需要删表吗？@白龙娘\n{NEED_DECISION_MARKER}",
            )
            self.assertTrue(f_res["needs_decision"])
            self.assertNotIn(NEED_DECISION_MARKER, f_res["send_text"])
            self.assertIn(NEED_DECISION_NOTICE, f_res["send_text"])

            await hub.submit_reply("r1", member_id="dragon", job_id=dj[0]["job_id"], text="日志已看")
            # Lead does NOT receive automatic report because decision_paused=True
            self.assertEqual(await hub.poll("r1", member_id="neko", timeout=0.0), [])
            self.assertTrue(hub.status("r1")["decision_paused"])

    async def test_delegation_round_limit_continue_and_hard_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(
                store,
                coalesce_window_ms=0,
                member_reply_probability=0.0,
                max_delegation_rounds=3,
                max_delegation_hard_cap=5,
            )
            hub.register("r1", member_id="neko", display_name="猫娘", role="lead", group_openid="G_N")
            hub.register("r1", member_id="dragon", display_name="白龙娘", role="member", group_openid="G_D")
            hub.ingest("r1", member_id="neko", text="开始迭代", msg_id="m1", group_openid="G_N", sender_name="E")

            # Rounds 1, 2, 3 execute automatically
            for r in (1, 2, 3):
                nj = (await hub.poll("r1", member_id="neko", timeout=0.0))[0]
                n_res = await hub.submit_reply(
                    "r1",
                    member_id="neko",
                    job_id=nj["job_id"],
                    text=f"第{r}轮 @白龙娘\n{DELEGATE_MARKER}",
                )
                self.assertNotIn(DELEGATE_MARKER, n_res["send_text"])
                self.assertNotIn("/continue", n_res["send_text"])
                dj = (await hub.poll("r1", member_id="dragon", timeout=0.0))[0]
                self.assertEqual(dj["delegation_round"], r)
                await hub.submit_reply("r1", member_id="dragon", job_id=dj["job_id"], text=f"完成{r}")

            # Round 4 hits default budget 3 -> paused with /continue hint
            nj4 = (await hub.poll("r1", member_id="neko", timeout=0.0))[0]
            n_res4 = await hub.submit_reply(
                "r1",
                member_id="neko",
                job_id=nj4["job_id"],
                text=f"第4轮 @白龙娘\n{DELEGATE_MARKER}",
            )
            self.assertNotIn(DELEGATE_MARKER, n_res4["send_text"])
            self.assertIn("/continue", n_res4["send_text"])
            self.assertTrue(hub.status("r1")["paused_delegation"])
            self.assertEqual(await hub.poll("r1", member_id="dragon", timeout=0.0), [])

            # /continue extends budget 3 -> 5 and runs round 4 & 5
            ctrl = hub.control("r1", action="continue", member_id="neko")
            self.assertTrue(ctrl["ok"])
            self.assertEqual(ctrl["new_budget"], 5)
            dj4 = (await hub.poll("r1", member_id="dragon", timeout=0.0))[0]
            self.assertEqual(dj4["delegation_round"], 4)
            await hub.submit_reply("r1", member_id="dragon", job_id=dj4["job_id"], text="完成4")

            nj5 = (await hub.poll("r1", member_id="neko", timeout=0.0))[0]
            await hub.submit_reply(
                "r1",
                member_id="neko",
                job_id=nj5["job_id"],
                text=f"第5轮 @白龙娘\n{DELEGATE_MARKER}",
            )
            dj5 = (await hub.poll("r1", member_id="dragon", timeout=0.0))[0]
            self.assertEqual(dj5["delegation_round"], 5)
            await hub.submit_reply("r1", member_id="dragon", job_id=dj5["job_id"], text="完成5")

            # Round 6 hits hard cap 5 -> permanently stopped, no /continue
            nj6 = (await hub.poll("r1", member_id="neko", timeout=0.0))[0]
            n_res6 = await hub.submit_reply(
                "r1",
                member_id="neko",
                job_id=nj6["job_id"],
                text=f"第6轮 @白龙娘\n{DELEGATE_MARKER}",
            )
            self.assertIn("硬上限", n_res6["send_text"])
            self.assertFalse(hub.status("r1")["paused_delegation"])
            self.assertFalse(hub.control("r1", action="continue")["ok"])

            # New user message clears any queued in-memory jobs
            hub.ingest("r1", member_id="neko", text="新话题", msg_id="m2", group_openid="G_N", sender_name="E", now_monotonic=999.0)
            self.assertEqual(hub.status("r1")["delegation_round"], 0)
            self.assertEqual(hub.status("r1")["delegation_budget"], 3)

    async def test_relay_summary_off_projection_and_config_example_loads(self) -> None:
        # 1. relay_mode="relay": member without ticket -> lead gets relay job with 【display_name】 prefix
        with tempfile.TemporaryDirectory() as td:
            hub = RoomHub(RoomStore(td), coalesce_window_ms=0, member_reply_probability=0.0)
            hub.register("r1", member_id="neko", display_name="猫娘", role="lead", group_openid="G_N")
            hub.register("r1", member_id="dragon", display_name="白龙娘", role="member", relay_mode="relay", group_openid="G_D")
            hub.register("r1", member_id="fish", display_name="大肥鱼", role="member", relay_mode="summary", group_openid="G_F")
            hub.register("r1", member_id="ghost", display_name="隐身", role="member", relay_mode="off", group_openid="G_G")

            # Only neko receives a msg_id ticket (e.g. group @ only or others' tickets expired)
            hub.ingest("r1", member_id="neko", text="汇总", msg_id="mn", group_openid="G_N", sender_name="E")
            nj = (await hub.poll("r1", member_id="neko", timeout=0.0))[0]
            await hub.submit_reply(
                "r1",
                member_id="neko",
                job_id=nj["job_id"],
                text=f"@白龙娘 @大肥鱼 @隐身 各报一句\n{DELEGATE_MARKER}",
            )

            dj = (await hub.poll("r1", member_id="dragon", timeout=0.0))[0]
            fj = (await hub.poll("r1", member_id="fish", timeout=0.0))[0]
            gj = (await hub.poll("r1", member_id="ghost", timeout=0.0))[0]

            d_res = await hub.submit_reply("r1", member_id="dragon", job_id=dj["job_id"], text="白龙内容")
            self.assertEqual((d_res["should_send"], d_res["delivery_mode"]), (False, "relay"))
            relay_job = (await hub.poll("r1", member_id="neko", timeout=0.0))[0]
            self.assertEqual(relay_job["kind"], "relay")
            self.assertEqual(relay_job["reply_msg_id"], "mn")
            self.assertIn("【白龙娘】", relay_job["relay_text"])
            self.assertIn("白龙内容", relay_job["relay_text"])

            f_res = await hub.submit_reply("r1", member_id="fish", job_id=fj["job_id"], text="大肥鱼内容")
            self.assertEqual((f_res["should_send"], f_res["delivery_mode"]), (False, "summary"))

            g_res = await hub.submit_reply("r1", member_id="ghost", job_id=gj["job_id"], text="隐身内容")
            self.assertEqual((g_res["should_send"], g_res["delivery_mode"]), (False, "off"))

            # Lead receives final delegation report carrying fish's pending summary (NOT ghost's off reply)
            rep_job = (await hub.poll("r1", member_id="neko", timeout=0.0))[0]
            self.assertEqual(rep_job["kind"], "report")
            self.assertIn("大肥鱼内容", rep_job["prompt"])
            self.assertNotIn("隐身内容", rep_job["prompt"])

        # 2. Expired ticket during service._handle_room_job send logs safely without crashing,
        #    and relay job sends directly to QQ without invoking acp.ask.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            store = RoomStore(data_dir / "rooms")
            hub = RoomHub(store, coalesce_window_ms=0, member_reply_probability=1.0)
            server = RoomHTTPServer(hub, host="127.0.0.1", port=0)
            await server.start()
            hub_url = f"http://127.0.0.1:{server.bound_port}"
            try:
                cfg = AppConfig(
                    qq_official=QQOfficialConfig(
                        app_id="app_n",
                        client_secret="sec_n",
                        group_enabled=True,
                        group_allow_active_fallback=False,
                        inbound_media_dir=str(data_dir / "in"),
                        outbound_media_dir=str(data_dir / "out"),
                    ),
                    acp_bridge=AcpBridgeConfig(workdir=str(root), prewarm_on_startup=False, mcp_enabled=False, sessions_file=str(data_dir / "s.json")),
                    arknights=ArknightsConfig(enabled=False, mock_mode=True),
                    runtime=RuntimeConfig(data_dir=str(data_dir), screenshot_dir=str(data_dir / "shots")),
                    room=RoomConfig(enabled=True, hub_url=hub_url, member_id="neko", display_name="猫娘", role="lead", group_bindings={"G_N": "main"}),
                )
                svc = AcpQQBridgeService(config=cfg, repo_dir=root)
                try:
                    # /continue when nothing paused returns friendly message
                    cont_txt = await svc._handle_quick_command(
                        OfficialQQMessage(msg_id="mc", user_openid="M1", text="/continue", chat_type="group", group_openid="G_N", is_mention_me=True)
                    )
                    assert cont_txt is not None
                    self.assertIn("没有等待续杯", cont_txt)

                    # relay job delivers directly without calling acp.ask
                    from mochipaw.room.models import DispatchJob

                    sent_relay: list[tuple[str, str | None]] = []

                    async def _fake_send_md(_u: str, text: str, reply_msg_id: str | None = None, **_kw: Any) -> str:
                        if text == "TRIGGER_EXPIRE":
                            raise GroupPassiveReplyExpiredError("expired")
                        sent_relay.append((text, reply_msg_id))
                        return "text"

                    with mock.patch.object(svc.acp, "ask", side_effect=AssertionError("relay must not call acp.ask")), mock.patch.object(
                        svc, "_send_markdown", side_effect=_fake_send_md
                    ):
                        await svc._handle_room_job(
                            DispatchJob(
                                job_id="j_rel",
                                room_id="main",
                                turn_id="t1",
                                member_id="neko",
                                kind="relay",
                                group_openid="G_N",
                                reply_msg_id="mn_rel",
                                relay_text="【白龙娘】\n代发测试",
                                is_lead=True,
                            )
                        )
                    self.assertEqual(sent_relay, [("【白龙娘】\n代发测试", "mn_rel")])

                    # GroupPassiveReplyExpiredError during direct reply does not crash and keeps event persisted
                    hub.register("main", member_id="neko", display_name="猫娘", role="lead", group_openid="G_N")
                    hub.ingest("main", member_id="neko", text="hi", msg_id="m_exp", group_openid="G_N", sender_name="E")
                    raw_job = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
                    fake_res = mock.Mock(ok=True, cancelled=False, superseded=False, response="TRIGGER_EXPIRE", error="", status="end_turn")
                    with mock.patch.object(svc.acp, "ask", return_value=fake_res), mock.patch.object(
                        svc, "_send_markdown", side_effect=_fake_send_md
                    ):
                        await svc._handle_room_job(DispatchJob.from_dict(raw_job))
                    self.assertTrue(any(e.text == "TRIGGER_EXPIRE" for e in store.tail("main", 10)))
                finally:
                    await svc.stop()
            finally:
                await server.stop()

        # 3. config.example.yaml parses cleanly with zero-intrusion defaults
        example_path = Path(__file__).resolve().parent.parent / "config.example.yaml"
        example_cfg = load_config(example_path, dotenv_path=None)
        self.assertFalse(example_cfg.qq_official.group_enabled)
        self.assertFalse(example_cfg.qq_official.group_allow_active_fallback)
        self.assertFalse(example_cfg.room.enabled)
        self.assertEqual(example_cfg.room.relay_mode, "summary")
        self.assertAlmostEqual(example_cfg.room.member_reply_probability, 0.5)
        self.assertEqual(example_cfg.room.port, 8770)
        self.assertEqual(example_cfg.room.max_peer_hops, 6)
        self.assertEqual(example_cfg.room.max_peer_hops_hard_cap, 12)
        self.assertEqual(example_cfg.room.max_peer_mentions_per_member, 2)


class RoomStageB4Tests(unittest.IsolatedAsyncioTestCase):
    def test_vote_parsing_and_tally_tiebreak(self) -> None:
        cands = [
            RoomMember(member_id="neko", display_name="哈基米猫娘", aliases=["猫娘"]),
            RoomMember(member_id="dragon", display_name="GPT 小姐", aliases=["白龙娘"]),
            RoomMember(member_id="fish", display_name="大肥鱼", aliases=["鲸鱼娘"]),
        ]
        # Ignore vote markers inside inline code / fenced code / links
        code_text = "不要看 `[[VOTE:「猫娘」]]`\n```\n[[VOTE:「猫娘」]]\n```\n实际投给白龙娘\n[[VOTE:「白龙娘」]]"
        self.assertEqual(parse_vote_target(code_text, cands, voter_id="fish"), ("dragon", "ok"))
        # Self-vote rejected by default, allowed when enabled
        self.assertEqual(parse_vote_target("[[VOTE:「大肥鱼」]]", cands, voter_id="fish", allow_self_vote=False), (None, "self_vote_rejected"))
        self.assertEqual(parse_vote_target("[[VOTE:「大肥鱼」]]", cands, voter_id="fish", allow_self_vote=True), ("fish", "ok"))
        # 2:1 winner
        r_win = tally_votes({"neko": "fish", "dragon": "fish", "fish": "dragon"}, ["neko", "dragon", "fish"])
        self.assertEqual((r_win["winner_id"], r_win["tiebreak"]), ("fish", False))
        # 1:1:1 tiebreak bounded via pick_one
        r_tie = tally_votes(
            {"neko": "dragon", "dragon": "fish", "fish": "neko"},
            ["neko", "dragon", "fish"],
            pick_one=lambda leaders: leaders[2],
        )
        self.assertEqual((r_tie["winner_id"], r_tie["tiebreak"]), ("fish", True))

    async def test_silent_election_lifecycle_inauguration_persistence_and_context_filter(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(
                store,
                coalesce_window_ms=0,
                member_reply_probability=0.0,
                election_enabled=True,
                election_interval_hours=24.0,
                election_allow_self_vote=False,
                shuffle_fn=lambda lst: None,  # deterministic: neko -> dragon -> fish
            )
            hub.register("main", member_id="neko", display_name="哈基米猫娘", role="lead", group_openid="G_N")
            hub.register("main", member_id="dragon", display_name="GPT 小姐", role="member", group_openid="G_D")
            hub.register("main", member_id="fish", display_name="大肥鱼", role="member", group_openid="G_F")

            started = hub.start_election("main", reason="manual", live=False)
            self.assertTrue(started["ok"])
            self.assertEqual(hub.status("main")["election"]["phase"], "speech")

            # Serial speeches (zero QQ sends)
            j1 = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            self.assertEqual(j1["kind"], "election_speech")
            self.assertEqual(await hub.poll("main", member_id="dragon", timeout=0.0), [])
            r1 = await hub.submit_reply("main", member_id="neko", job_id=j1["job_id"], text="猫娘连任喵！")
            self.assertFalse(r1["should_send"])

            j2 = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            self.assertIn("猫娘连任喵！", j2["prompt"])
            r2 = await hub.submit_reply("main", member_id="dragon", job_id=j2["job_id"], text="本龙最能干！")
            self.assertFalse(r2["should_send"])

            j3 = (await hub.poll("main", member_id="fish", timeout=0.0))[0]
            self.assertIn("本龙最能干！", j3["prompt"])
            r3 = await hub.submit_reply("main", member_id="fish", job_id=j3["job_id"], text="本鱼想吃白米饭！")
            self.assertFalse(r3["should_send"])

            # Parallel vote phase -> fish wins 2:1 (self-vote rejected for fish if she tried)
            self.assertEqual(hub.status("main")["election"]["phase"], "vote")
            vn = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            vd = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            vf = (await hub.poll("main", member_id="fish", timeout=0.0))[0]
            self.assertEqual((vn["kind"], vd["kind"], vf["kind"]), ("election_vote", "election_vote", "election_vote"))

            rn = await hub.submit_reply("main", member_id="neko", job_id=vn["job_id"], text="投鱼\n[[VOTE:「大肥鱼」]]")
            rd = await hub.submit_reply("main", member_id="dragon", job_id=vd["job_id"], text="哼投鱼\n[[VOTE:「大肥鱼」]]")
            rf = await hub.submit_reply("main", member_id="fish", job_id=vf["job_id"], text="投自己\n[[VOTE:「大肥鱼」]]")
            self.assertFalse(rn["should_send"] or rd["should_send"] or rf["should_send"])

            self.assertIsNone(hub.status("main")["election"])
            self.assertEqual(hub.resolve_lead_id("main"), "fish")
            self.assertTrue(hub.status("main")["pending_inauguration"])

            # Reload in a fresh RoomStore + RoomHub -> fish stays lead and inauguration is still pending
            reloaded_store = RoomStore(td)
            self.assertEqual(reloaded_store.current_lead_id("main"), "fish")
            self.assertIsNotNone(reloaded_store.pending_inauguration("main"))

            hub2 = RoomHub(reloaded_store, coalesce_window_ms=0, member_reply_probability=0.0, election_enabled=True, election_interval_hours=24.0)
            hub2.register("main", member_id="neko", display_name="哈基米猫娘", role="lead", group_openid="G_N", last_seen_seq=0)
            hub2.register("main", member_id="fish", display_name="大肥鱼", role="member", group_openid="G_F", last_seen_seq=0)
            # Also inject a raw slash-command user event and confirm it & election speeches are excluded from context
            reloaded_store.append("main", RoomEvent(room_id="main", kind="user", speaker_id="u1", speaker_name="E", role="user", text="/status"))
            ctx_fish, _ = hub2.build_incremental_context("main", "fish")
            self.assertNotIn("猫娘连任喵！", ctx_fish)
            self.assertNotIn("/status", ctx_fish)
            self.assertNotIn("开始后台静默主控选举", ctx_fish)

            # Next user message triggers fish (new lead) with inauguration hint; after reply, persisted done!
            hub2.ingest("main", member_id="fish", text="早安", msg_id="m_am", group_openid="G_F", sender_name="E")
            fj = (await hub2.poll("main", member_id="fish", timeout=0.0))[0]
            self.assertIn("当选为新任主控", fj["prompt"])
            self.assertIn("/room tail", fj["prompt"])
            await hub2.submit_reply("main", member_id="fish", job_id=fj["job_id"], text="早安，本鱼今日正式登基！")
            self.assertIsNone(reloaded_store.pending_inauguration("main"))
            self.assertIsNone(RoomStore(td).pending_inauguration("main"))

            # Scheduled election does NOT fire right away, and fires after interval elapses
            self.assertEqual(hub2.check_scheduled_elections(now=time.time() + 60.0), [])
            fired = hub2.check_scheduled_elections(now=time.time() + 25 * 3600.0)
            self.assertEqual(fired, ["main"])
            # /stop cancels active election
            ctrl_stop = hub2.control("main", action="stop")
            self.assertTrue(ctrl_stop["election_cancelled"])
            self.assertIsNone(hub2.status("main")["election"])

    async def test_command_isolation_admin_gate_and_deepseek_persona_file(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        common_persona = repo_root / "personas" / "common.md"
        gpt_persona = repo_root / "personas" / "codex.md"
        gem_persona = repo_root / "personas" / "gemini.md"
        ds_persona = repo_root / "personas" / "deepseek.md"
        for pf in (common_persona, gpt_persona, gem_persona, ds_persona):
            self.assertTrue(pf.is_file(), f"missing persona file: {pf}")
        self.assertIn("你在和熟悉的网友聊天", common_persona.read_text(encoding="utf-8"))
        self.assertIn("贴吧老用户气质", ds_persona.read_text(encoding="utf-8"))
        ex_cfg = load_config(repo_root / "config.example.yaml", dotenv_path=None)
        self.assertEqual(ex_cfg.acp_bridge.persona_common, r"personas\common.md")
        self.assertEqual(ex_cfg.acp_bridge.personas.get("deepseek"), r"personas\deepseek.md")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            from mochipaw.bridge.acp_runner import AcpRunner

            isolated_ws = data_dir / "ws"
            isolated_ws.mkdir(parents=True, exist_ok=True)
            runner = AcpRunner(
                AcpBridgeConfig(
                    backend="dsh",
                    workdir=str(isolated_ws),
                    sessions_file=str(data_dir / "s_p.json"),
                    persona_common=str(common_persona),
                    personas={"deepseek": str(ds_persona), "codex": str(gpt_persona), "gemini": str(gem_persona)},
                )
            )
            pkey, disp, prompt_txt = runner.resolve_persona("u1", backend="dsh")
            self.assertEqual((pkey, disp), ("deepseek", "DSH"))
            self.assertIn("贴吧老用户气质", prompt_txt)
            self.assertIn("不使用 emoji、颜文字", prompt_txt)
            _, disp_gpt, prompt_gpt = runner.resolve_persona("u1", backend="codex")
            self.assertEqual(disp_gpt, "GPT")
            self.assertIn("递台阶", prompt_gpt)
            self.assertIn("你在和熟悉的网友聊天", prompt_gpt)
            _, disp_gem, prompt_gem = runner.resolve_persona("u1", backend="agy")
            self.assertEqual(disp_gem, "Gemini")
            self.assertIn("乐子人属性", prompt_gem)
            self.assertIn("你在和熟悉的网友聊天", prompt_gem)
            store = RoomStore(data_dir / "rooms")
            hub = RoomHub(store, coalesce_window_ms=0)
            server = RoomHTTPServer(hub, host="127.0.0.1", port=0)
            await server.start()
            hub_url = f"http://127.0.0.1:{server.bound_port}"
            try:
                cfg = AppConfig(
                    qq_official=QQOfficialConfig(
                        app_id="a1",
                        client_secret="s1",
                        group_enabled=True,
                        allowed_group_admin_openids=["ADMIN_M"],
                        inbound_media_dir=str(data_dir / "in"),
                        outbound_media_dir=str(data_dir / "out"),
                    ),
                    acp_bridge=AcpBridgeConfig(workdir=str(root), prewarm_on_startup=False, mcp_enabled=False, sessions_file=str(data_dir / "s.json")),
                    arknights=ArknightsConfig(enabled=False, mock_mode=True),
                    runtime=RuntimeConfig(data_dir=str(data_dir), screenshot_dir=str(data_dir / "shots")),
                    room=RoomConfig(enabled=True, hub_url=hub_url, member_id="dragon", display_name="GPT 小姐", role="member", group_bindings={"G1": "main"}),
                )
                svc = AcpQQBridgeService(config=cfg, repo_dir=root)
                try:
                    hub.register("main", member_id="neko", display_name="猫娘", role="lead", group_openid="G0")
                    hub.register("main", member_id="dragon", display_name="GPT 小姐", role="member", group_openid="G1")

                    # Non-admin denied /room elect & /room lead
                    denied = await svc._handle_quick_command(
                        OfficialQQMessage(msg_id="m1", user_openid="GUEST", text="/room elect", chat_type="group", group_openid="G1", is_mention_me=True)
                    )
                    assert denied is not None
                    self.assertIn("权限不足", denied)

                    # Admin can appoint lead via /room lead
                    ok_lead = await svc._handle_quick_command(
                        OfficialQQMessage(msg_id="m2", user_openid="ADMIN_M", text="/room lead @猫娘", chat_type="group", group_openid="G1", is_mention_me=True)
                    )
                    assert ok_lead is not None
                    self.assertIn("已任命", ok_lead)

                    # Bystander bot ignores `@OtherBot 状态` and `@Me /unknown` without ingesting or calling acp.ask
                    with mock.patch.object(svc.acp, "ask", side_effect=AssertionError("command must never reach CLI")), mock.patch.object(
                        svc, "_ingest_room_message", side_effect=AssertionError("command must never be ingested")
                    ), mock.patch.object(svc, "_send_text", new_callable=mock.AsyncMock):
                        await svc.handle_inbound_message(
                            OfficialQQMessage(
                                msg_id="m3",
                                user_openid="ADMIN_M",
                                text="状态",
                                raw_text="<@!OTHER_BOT> 状态",
                                chat_type="group",
                                group_openid="G1",
                                is_mention_me=False,
                            )
                        )
                        await svc.handle_inbound_message(
                            OfficialQQMessage(
                                msg_id="m4",
                                user_openid="ADMIN_M",
                                text="/unknown_cmd",
                                chat_type="group",
                                group_openid="G1",
                                is_mention_me=True,
                            )
                        )
                        await svc.handle_inbound_message(
                            OfficialQQMessage(
                                msg_id="m5",
                                user_openid="ADMIN_M",
                                text="/status",
                                chat_type="group",
                                group_openid="G1",
                                is_mention_me=True,
                            )
                        )
                finally:
                    await svc.stop()
            finally:
                await server.stop()


    async def test_live_manual_election_uses_deposited_tickets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(store, coalesce_window_ms=0, shuffle_fn=lambda lst: None)
            hub.register("main", member_id="neko", display_name="哈基米猫娘", role="lead", group_openid="G_N")
            hub.register("main", member_id="dragon", display_name="GPT 小姐", role="member", group_openid="G_D")

            # Scheduled elections always run silent even when tickets exist and live=True is requested
            hub.deposit_ticket("main", member_id="neko", msg_id="mn", group_openid="G_N", sender_openid="U_N", uses_left=4)
            hub.deposit_ticket("main", member_id="dragon", msg_id="md", group_openid="G_D", sender_openid="U_D", uses_left=5)
            sched = hub.start_election("main", reason="scheduled", live=True)
            self.assertFalse(sched["live"])
            hub.control("main", action="stop")

            # Manual live election broadcasts speeches, votes, and final winner relay using each bot's own ticket
            started = hub.start_election("main", reason="manual", live=True)
            self.assertTrue(started["ok"])
            self.assertTrue(started["live"])
            self.assertIn("现场直播", started["message"])

            sn = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            self.assertFalse(sn["meta"]["silent_turn"])
            rn = await hub.submit_reply("main", member_id="neko", job_id=sn["job_id"], text="猫娘竞选喵！")
            self.assertEqual((rn["should_send"], rn["reply_msg_id"], rn["group_openid"]), (True, "mn", "G_N"))
            self.assertIn("🎤【竞选发言】", rn["send_text"])

            sd = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            rd = await hub.submit_reply("main", member_id="dragon", job_id=sd["job_id"], text="本龙竞选！")
            self.assertEqual((rd["should_send"], rd["reply_msg_id"], rd["group_openid"]), (True, "md", "G_D"))

            vn = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            vd = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            rvn = await hub.submit_reply("main", member_id="neko", job_id=vn["job_id"], text="投龙\n[[VOTE:「GPT 小姐」]]")
            self.assertEqual((rvn["should_send"], rvn["reply_msg_id"]), (True, "mn"))
            self.assertIn("🗳️【投票】", rvn["send_text"])
            # dragon self-vote rejected -> dragon wins 1:0
            rvd = await hub.submit_reply("main", member_id="dragon", job_id=vd["job_id"], text="投自己\n[[VOTE:「GPT 小姐」]]")
            self.assertEqual((rvd["should_send"], rvd["reply_msg_id"]), (True, "md"))

            self.assertEqual(hub.resolve_lead_id("main"), "dragon")
            # Winner gets live result announcement relay job first; inauguration stays pending until relay acks
            rel = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            self.assertEqual(rel["kind"], "relay")
            self.assertEqual(rel["reply_msg_id"], "md")
            self.assertIn("👑【选举结果】", rel["relay_text"])
            self.assertEqual(await hub.poll("main", member_id="dragon", timeout=0.0), [])
            self.assertIsNotNone(store.pending_inauguration("main"))

            # After relay ack, winner immediately receives live `election_inauguration` job
            await hub.submit_reply("main", member_id="dragon", job_id=rel["job_id"], text="")
            inaug = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            self.assertEqual(inaug["kind"], "election_inauguration")
            self.assertTrue(inaug["is_lead"])
            self.assertFalse(inaug["meta"]["silent_turn"])
            self.assertEqual(inaug["reply_msg_id"], "md")
            self.assertIn("就职感言", inaug["prompt"])
            ri = await hub.submit_reply("main", member_id="dragon", job_id=inaug["job_id"], text="哼，本龙实至名归！")
            self.assertEqual((ri["should_send"], ri["reply_msg_id"], ri["group_openid"]), (True, "md", "G_D"))
            self.assertIn("🎉【就职感言】", ri["send_text"])
            self.assertIsNone(store.pending_inauguration("main"))
            self.assertIsNone(RoomStore(td).pending_inauguration("main"))
            # Inauguration speech is archived with its own kind and excluded from incremental CLI context
            self.assertTrue(any(e.kind == "election_inauguration" and "实至名归" in e.text for e in store.tail("main", 10)))
            ctx_neko, _ = hub.build_incremental_context("main", "neko")
            self.assertNotIn("实至名归", ctx_neko)

    async def test_live_inauguration_reelection_budget_sibling_relay_and_fallback(self) -> None:
        # 1. Initiator reelection fits exact 5-reply passive budget (1 ack + speech + vote + relay + inauguration)
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(store, coalesce_window_ms=0, shuffle_fn=lambda lst: None, pick_one=lambda leaders: "neko")
            hub.register("main", member_id="neko", display_name="哈基米猫娘", role="lead", group_openid="G_N")
            hub.register("main", member_id="dragon", display_name="GPT 小姐", role="member", group_openid="G_D")
            hub.deposit_ticket("main", member_id="neko", msg_id="mn", group_openid="G_N", sender_openid="U_N", uses_left=4)
            hub.deposit_ticket("main", member_id="dragon", msg_id="md", group_openid="G_D", sender_openid="U_D", uses_left=5)
            hub.start_election("main", reason="manual", live=True)

            sn = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="neko", job_id=sn["job_id"], text="连任喵")
            sd = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="dragon", job_id=sd["job_id"], text="本龙上")
            vn = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            vd = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="neko", job_id=vn["job_id"], text="[[VOTE:「GPT 小姐」]]")
            await hub.submit_reply("main", member_id="dragon", job_id=vd["job_id"], text="[[VOTE:「哈基米猫娘」]]")

            self.assertEqual(hub.resolve_lead_id("main"), "neko")
            rel = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            self.assertEqual(rel["kind"], "relay")
            await hub.submit_reply("main", member_id="neko", job_id=rel["job_id"], text="")
            inaug = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            self.assertEqual(inaug["kind"], "election_inauguration")
            ri = await hub.submit_reply("main", member_id="neko", job_id=inaug["job_id"], text="谢谢大家支持连任喵！")
            self.assertTrue(ri["should_send"])
            self.assertIn("🎉【连任感言】", ri["send_text"])
            self.assertIsNone(store.pending_inauguration("main"))

        # 2. Winner has only 1 ticket left after voting -> sibling announces relay so winner keeps its last ticket
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(store, coalesce_window_ms=0, shuffle_fn=lambda lst: None)
            hub.register("main", member_id="neko", display_name="哈基米猫娘", role="lead", group_openid="G_N")
            hub.register("main", member_id="dragon", display_name="GPT 小姐", role="member", group_openid="G_D")
            hub.deposit_ticket("main", member_id="neko", msg_id="mn", group_openid="G_N", sender_openid="U_N", uses_left=5)
            hub.deposit_ticket("main", member_id="dragon", msg_id="md", group_openid="G_D", sender_openid="U_D", uses_left=3)
            hub.start_election("main", reason="manual", live=True)

            sn = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="neko", job_id=sn["job_id"], text="猫")
            sd = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="dragon", job_id=sd["job_id"], text="龙")
            vn = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            vd = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="neko", job_id=vn["job_id"], text="[[VOTE:「GPT 小姐」]]")
            await hub.submit_reply("main", member_id="dragon", job_id=vd["job_id"], text="[[VOTE:「GPT 小姐」]]")

            # neko announces relay (dragon has 1 left, preserved for inauguration)
            self.assertEqual(await hub.poll("main", member_id="dragon", timeout=0.0), [])
            rel = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            self.assertEqual(rel["kind"], "relay")
            await hub.submit_reply("main", member_id="neko", job_id=rel["job_id"], text="")
            inaug = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            self.assertEqual(inaug["kind"], "election_inauguration")
            ri = await hub.submit_reply("main", member_id="dragon", job_id=inaug["job_id"], text="压线感言！")
            self.assertTrue(ri["should_send"])
            self.assertIsNone(store.pending_inauguration("main"))

        # 3. Failure & user-interruption fallback keep inauguration pending for next user message with live wording
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(store, coalesce_window_ms=0, member_reply_probability=0.0, shuffle_fn=lambda lst: None)
            hub.register("main", member_id="neko", display_name="哈基米猫娘", role="lead", group_openid="G_N")
            hub.register("main", member_id="dragon", display_name="GPT 小姐", role="member", group_openid="G_D")
            hub.deposit_ticket("main", member_id="neko", msg_id="mn", group_openid="G_N", sender_openid="U_N", uses_left=4)
            hub.deposit_ticket("main", member_id="dragon", msg_id="md", group_openid="G_D", sender_openid="U_D", uses_left=5)
            hub.start_election("main", reason="manual", live=True)

            sn = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="neko", job_id=sn["job_id"], text="猫")
            sd = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="dragon", job_id=sd["job_id"], text="龙")
            vn = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            vd = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="neko", job_id=vn["job_id"], text="[[VOTE:「GPT 小姐」]]")
            await hub.submit_reply("main", member_id="dragon", job_id=vd["job_id"], text="[[VOTE:「GPT 小姐」]]")

            rel = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            await hub.submit_reply("main", member_id="dragon", job_id=rel["job_id"], text="")
            inaug = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            # New user message interrupts before live inauguration replies -> stale reply ignored, next turn injects live hint
            hub.ingest("main", member_id="dragon", text="恭喜呀", msg_id="m_next", group_openid="G_D", sender_name="E")
            stale = await hub.submit_reply(
                "main", member_id="dragon", job_id=inaug["job_id"], turn_id=inaug["turn_id"], text="迟到的感言"
            )
            self.assertFalse(stale["should_send"])
            self.assertEqual(stale["reason"], "stale_election_job")
            next_job = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            self.assertIn("现场主控选举", next_job["prompt"])
            self.assertNotIn("后台静默", next_job["prompt"])
            await hub.submit_reply("main", member_id="dragon", job_id=next_job["job_id"], text="谢啦，本龙上任！")
            self.assertIsNone(store.pending_inauguration("main"))

    async def test_qq_group_mention_is_you_structured_username_and_ready_reregister(self) -> None:
        # 1. QQOfficialBotClient detects `is_you: true` even when `id`/`member_openid` is a hashed openid != READY user.id
        received: list[OfficialQQMessage] = []
        ready_called = asyncio.Event()

        async def _on_msg(m: OfficialQQMessage) -> None:
            received.append(m)

        async def _on_ready() -> None:
            ready_called.set()

        cfg = QQOfficialConfig(
            app_id="a1",
            client_secret="s1",
            group_enabled=True,
            allowed_group_openids=["G1"],
            group_require_mention=False,
        )
        bot = QQOfficialBotClient(config=cfg, on_message=_on_msg, on_ready=_on_ready)
        await bot._handle_dispatch("READY", {"session_id": "s1", "user": {"id": "10000000000000000001", "username": "Gemini"}})
        await asyncio.wait_for(ready_called.wait(), timeout=2.0)

        await bot._handle_dispatch(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "msg_at_me",
                "group_openid": "G1",
                "author": {"member_openid": "USER_1", "member_nickname": "Alice", "bot": False},
                "content": "<@AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA> 说句话来",
                "mentions": [
                    {
                        "bot": True,
                        "id": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                        "is_you": True,
                        "member_nickname": "Gemini",
                        "member_openid": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                        "username": "Gemini",
                    }
                ],
            },
        )
        await bot._handle_dispatch(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "msg_at_other",
                "group_openid": "G1",
                "author": {"member_openid": "USER_1", "member_nickname": "Alice", "bot": False},
                "content": "<@9999999999999999> 说句话来",
                "mentions": [
                    {
                        "bot": True,
                        "id": "9999999999999999",
                        "is_you": False,
                        "member_nickname": "Chatgpt",
                        "member_openid": "9999999999999999",
                        "username": "Chatgpt",
                    }
                ],
            },
        )
        await asyncio.sleep(0.05)
        by_id = {m.msg_id: m for m in received}
        self.assertTrue(by_id["msg_at_me"].is_mention_me)
        self.assertFalse(by_id["msg_at_other"].is_mention_me)
        await bot.close()

        # 2. RoomHub routes to @Gemini exclusively even if reported first by another bot with empty bot_user_id,
        #    and never hijacks explicit human mentions (`bot: False`)
        members = [
            RoomMember(member_id="neko", display_name="哈基米猫娘", aliases=["猫娘", "Gemini"], bot_user_id=""),
            RoomMember(member_id="dragon", display_name="GPT 小姐", aliases=["白龙娘", "Chatgpt"], bot_user_id=""),
            RoomMember(member_id="fish", display_name="大肥鱼", aliases=["鲸鱼娘", "Deepseek"], bot_user_id=""),
        ]
        bot_mentions = [
            {
                "bot": True,
                "id": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                "is_you": False,
                "member_nickname": "Gemini",
                "member_openid": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                "username": "Gemini",
            }
        ]
        self.assertEqual(
            resolve_user_explicit_mentions("<@AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA> 说句话来", "说句话来", bot_mentions, set(), members),
            ["neko"],
        )
        human_mentions = [{"bot": False, "id": "H1", "is_you": False, "member_nickname": "Gemini", "username": "Gemini"}]
        self.assertEqual(
            resolve_user_explicit_mentions("<@H1> 说句话来", "说句话来", human_mentions, set(), members),
            [],
        )

        # End-to-end Hub routing: fish is lead, dragon reports @Gemini -> ONLY neko is dispatched (NOT fish)
        with tempfile.TemporaryDirectory() as td:
            hub = RoomHub(RoomStore(td), coalesce_window_ms=0, member_reply_probability=0.0)
            hub.register("main", member_id="neko", display_name="哈基米猫娘", role="member", aliases=["Gemini"], group_openid="G_N")
            hub.register("main", member_id="dragon", display_name="GPT 小姐", role="member", aliases=["Chatgpt"], group_openid="G_D")
            hub.register("main", member_id="fish", display_name="大肥鱼", role="lead", aliases=["Deepseek"], group_openid="G_F")
            hub.ingest(
                "main",
                member_id="dragon",
                text="说句话来",
                raw_text="<@AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA> 说句话来",
                msg_id="md1",
                group_openid="G_D",
                sender_name="Alice",
                is_mention_me=False,
                mentions=bot_mentions,
            )
            self.assertEqual(await hub.poll("main", member_id="fish", timeout=0.0), [])
            self.assertEqual(await hub.poll("main", member_id="dragon", timeout=0.0), [])
            nj = await hub.poll("main", member_id="neko", timeout=0.0)
            self.assertEqual(len(nj), 1)
            self.assertEqual(nj[0]["kind"], "user")

    async def test_group_active_fallback_unlocked_in_client_room_hub_and_service(self) -> None:
        from mochipaw.room.models import DispatchJob

        # 1. QQOfficialBotClient with group_allow_active_fallback=True:
        #    passive-first, active fallback on expired/missing/40054005, and NO wasted active retry on 11253 markdown denial.
        platform = _MockQQPlatform(allow_stream_messages=False)
        await platform.start()
        try:
            base_url = f"http://127.0.0.1:{platform.http_port}"

            async def _noop(_m: OfficialQQMessage) -> None:
                return None

            cfg_active = QQOfficialConfig(
                app_id="app_act",
                client_secret="sec_act",
                api_base_url=base_url,
                token_url=f"{base_url}/app/getAppAccessToken",
                markdown_mode="auto",
                group_enabled=True,
                group_allow_active_fallback=True,
                group_passive_reply_window_seconds=3500,
            )
            client = QQOfficialBotClient(cfg_active, on_message=_noop)
            try:
                # Missing ticket -> active group message (no msg_id)
                await client.send_c2c_text("M1", "active no ticket", group_openid="G_ACT")
                self.assertEqual(platform.sent_messages[-1]["path"], "/v2/groups/G_ACT/messages")
                self.assertNotIn("msg_id", platform.sent_messages[-1]["payload"])

                # Valid passive ticket -> prefers passive msg_id
                client._last_inbound_msg["group:G_ACT"] = ("grp_valid", time.monotonic())
                await client.send_c2c_text("M1", "passive first", group_openid="G_ACT")
                self.assertEqual(platform.sent_messages[-1]["payload"].get("msg_id"), "grp_valid")

                # Expired passive ticket -> active fallback
                client._last_inbound_msg["group:G_ACT"] = ("grp_old", time.monotonic() - 4000)
                await client.send_c2c_text("M1", "expired fallback", group_openid="G_ACT")
                self.assertNotIn("msg_id", platform.sent_messages[-1]["payload"])

                # Server-rejected passive (40054005) -> retries as active
                platform.fail_passive_once = True
                platform._failed_passive_already = False
                client._last_inbound_msg["group:G_ACT"] = ("grp_rej", time.monotonic())
                await client.send_c2c_text("M1", "retry active", group_openid="G_ACT")
                self.assertNotIn("msg_id", platform.sent_messages[-1]["payload"])

                # 11253 native markdown denial with valid passive ticket -> falls back to PASSIVE plain text (no active msg_type=2 retry)
                client._last_inbound_msg["group:G_ACT"] = ("grp_md", time.monotonic())
                orig_post_api = client._post_api
                md_calls: list[dict[str, Any]] = []

                async def _post_api_md_denied(path: str, payload: dict[str, Any]) -> dict[str, Any]:
                    if payload.get("msg_type") == 2:
                        md_calls.append(dict(payload))
                        req = httpx.Request("POST", f"{base_url}{path}")
                        resp = httpx.Response(403, text='{"code": 11253, "message": "privilege denied"}', request=req)
                        raise httpx.HTTPStatusError("11253 privilege", request=req, response=resp)
                    return await orig_post_api(path, payload)

                with mock.patch.object(client, "_post_api", side_effect=_post_api_md_denied):
                    fmt = await client.send_c2c_markdown("M1", "短句测试", group_openid="G_ACT")
                self.assertEqual(fmt, "text")
                self.assertEqual(len(md_calls), 1)
                self.assertEqual(md_calls[0].get("msg_id"), "grp_md")
                self.assertEqual(platform.sent_messages[-1]["payload"].get("msg_id"), "grp_md")
            finally:
                await client.close()

            # 2. RoomHub + AcpQQBridgeService with group_allow_active_fallback=True sends active group replies & relays
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                data_dir = root / "data"
                store = RoomStore(data_dir / "rooms")
                hub = RoomHub(store, coalesce_window_ms=0, member_reply_probability=1.0)
                server = RoomHTTPServer(hub, host="127.0.0.1", port=0)
                await server.start()
                hub_url = f"http://127.0.0.1:{server.bound_port}"
                try:
                    cfg = AppConfig(
                        qq_official=QQOfficialConfig(
                            app_id="app_act2",
                            client_secret="sec_act2",
                            api_base_url=base_url,
                            token_url=f"{base_url}/app/getAppAccessToken",
                            markdown_mode="text",
                            group_enabled=True,
                            group_allow_active_fallback=True,
                            inbound_media_dir=str(data_dir / "in"),
                            outbound_media_dir=str(data_dir / "out"),
                        ),
                        acp_bridge=AcpBridgeConfig(workdir=str(root), prewarm_on_startup=False, mcp_enabled=False, sessions_file=str(data_dir / "s.json")),
                        arknights=ArknightsConfig(enabled=False, mock_mode=True),
                        runtime=RuntimeConfig(data_dir=str(data_dir), screenshot_dir=str(data_dir / "shots")),
                        room=RoomConfig(enabled=True, hub_url=hub_url, member_id="neko", display_name="Gemini", role="lead", group_bindings={"G_ROOM": "main"}),
                    )
                    svc = AcpQQBridgeService(config=cfg, repo_dir=root)
                    try:
                        # Bot registers allow_active_fallback=True into RoomHub
                        payload = svc._register_payload_for_room("main")
                        self.assertTrue(payload["allow_active_fallback"])
                        rclient = svc._ensure_room_client()
                        assert rclient is not None
                        await rclient.register("main", payload)
                        self.assertTrue(hub._state("main").members["neko"].allow_active_fallback)

                        # Turn with NO passive ticket still delivers via active group message
                        hub.ingest("main", member_id="neko", text="hello", msg_id="", group_openid="G_ROOM", sender_name="Kanna")
                        raw_job = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
                        sent_before = len(platform.sent_messages)
                        fake_res = mock.Mock(ok=True, cancelled=False, superseded=False, response="主动群消息成功", error="", status="end_turn")
                        with mock.patch.object(svc.acp, "ask", return_value=fake_res):
                            await svc._handle_room_job(DispatchJob.from_dict(raw_job))
                        self.assertEqual(len(platform.sent_messages), sent_before + 1)
                        self.assertEqual(platform.sent_messages[-1]["path"], "/v2/groups/G_ROOM/messages")
                        self.assertNotIn("msg_id", platform.sent_messages[-1]["payload"])
                        self.assertIn("主动群消息成功", platform.sent_messages[-1]["payload"]["content"])

                        # Relay job with empty reply_msg_id delivers actively when group_allow_active_fallback=True
                        sent_before_relay = len(platform.sent_messages)
                        await svc._handle_room_job(
                            DispatchJob(
                                job_id="j_rel_act",
                                room_id="main",
                                turn_id="t_act",
                                member_id="neko",
                                kind="relay",
                                group_openid="G_ROOM",
                                reply_msg_id="",
                                relay_text="👑【选举结果】主动播报",
                                is_lead=True,
                            )
                        )
                        self.assertEqual(len(platform.sent_messages), sent_before_relay + 1)
                        self.assertNotIn("msg_id", platform.sent_messages[-1]["payload"])
                        self.assertIn("主动播报", platform.sent_messages[-1]["payload"]["content"])
                    finally:
                        await svc.stop()
                finally:
                    await server.stop()
        finally:
            await platform.stop()

        # 3. Live election with ZERO passive tickets succeeds end-to-end when members allow active fallback
        with tempfile.TemporaryDirectory() as td:
            hub = RoomHub(
                RoomStore(td),
                coalesce_window_ms=0,
                election_enabled=True,
                election_allow_self_vote=False,
                shuffle_fn=lambda arr: None,
            )
            hub.register("main", member_id="neko", display_name="Gemini", role="lead", group_openid="G_N", allow_active_fallback=True)
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="member", group_openid="G_D", allow_active_fallback=True)
            started = hub.start_election("main", reason="manual_active_test", live=True)
            self.assertTrue(started["ok"])
            self.assertTrue(started["live"])

            # Speeches stream live with delivery_mode=election_live_active and empty reply_msg_id
            j1 = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            r1 = await hub.submit_reply("main", member_id="neko", job_id=j1["job_id"], turn_id=j1["turn_id"], text="猫娘拉票")
            self.assertTrue(r1["should_send"])
            self.assertEqual(r1["delivery_mode"], "election_live_active")
            self.assertEqual(r1["reply_msg_id"], "")

            j2 = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            r2 = await hub.submit_reply("main", member_id="dragon", job_id=j2["job_id"], turn_id=j2["turn_id"], text="白龙拉票")
            self.assertTrue(r2["should_send"])
            self.assertEqual(r2["delivery_mode"], "election_live_active")

            # Votes stream live actively
            v1 = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            rv1 = await hub.submit_reply("main", member_id="neko", job_id=v1["job_id"], turn_id=v1["turn_id"], text="[[VOTE:dragon]]\n投白龙")
            self.assertTrue(rv1["should_send"])
            self.assertEqual(rv1["delivery_mode"], "election_live_active")

            v2 = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            rv2 = await hub.submit_reply("main", member_id="dragon", job_id=v2["job_id"], turn_id=v2["turn_id"], text="[[VOTE:neko]]\n投猫娘")
            self.assertTrue(rv2["should_send"])

            # Tiebreak/winner announces result via active relay (reply_msg_id="") and then gives live active inauguration
            winner_id = hub.resolve_lead_id("main")
            assert winner_id in ("neko", "dragon")
            relay_jobs = await hub.poll("main", member_id=winner_id, timeout=0.0)
            self.assertEqual(len(relay_jobs), 1)
            self.assertEqual(relay_jobs[0]["kind"], "relay")
            self.assertEqual(relay_jobs[0]["reply_msg_id"], "")
            await hub.submit_reply("main", member_id=winner_id, job_id=relay_jobs[0]["job_id"], turn_id=relay_jobs[0]["turn_id"], ok=True, text="")

            inaug_jobs = await hub.poll("main", member_id=winner_id, timeout=0.0)
            self.assertEqual(len(inaug_jobs), 1)
            self.assertEqual(inaug_jobs[0]["kind"], "election_inauguration")
            self.assertEqual(inaug_jobs[0]["reply_msg_id"], "")
            r_in = await hub.submit_reply("main", member_id=winner_id, job_id=inaug_jobs[0]["job_id"], turn_id=inaug_jobs[0]["turn_id"], ok=True, text="谢谢大家！")
            self.assertTrue(r_in["should_send"])
            self.assertEqual(r_in["delivery_mode"], "election_live_active")
            self.assertEqual(r_in["reply_msg_id"], "")
            self.assertIsNone(hub.store.pending_inauguration("main"))

    async def test_mid_sentence_mention_dedup_lead_gate_order_timestamps_and_per_member_attachments(self) -> None:
        import re as _re

        # 1. Mid/trailing per-app <@HASH> tags merge into a single turn, clean text, and keep exclusive routing
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(store, coalesce_window_ms=40, member_reply_probability=1.0, lead_release_grace_seconds=0.0)
            hub.register("main", member_id="neko", display_name="Gemini", role="member", group_openid="G_N")
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G_D")
            hub.register("main", member_id="fish", display_name="Deepseek", role="member", group_openid="G_F")

            r1 = hub.ingest(
                "main",
                member_id="fish",
                text="你为什么要保护一个菜比<@14CC78C71FA5E57D31B241431FAD631D>",
                raw_text="你为什么要保护一个菜比<@14CC78C71FA5E57D31B241431FAD631D> ",
                msg_id="mf_1",
                group_openid="G_F",
                sender_name="Kanna",
                is_mention_me=True,
                mentions=[{"bot": True, "id": "14CC78C71FA5E57D31B241431FAD631D", "username": "Deepseek"}],
            )
            r2 = hub.ingest(
                "main",
                member_id="neko",
                text="你为什么要保护一个菜比<@F94D531AECF953DB3B8CB2B1858D1238>",
                raw_text="你为什么要保护一个菜比<@F94D531AECF953DB3B8CB2B1858D1238> ",
                msg_id="mn_1",
                group_openid="G_N",
                sender_name="Kanna",
                is_mention_me=False,
                mentions=[{"bot": True, "id": "F94D531AECF953DB3B8CB2B1858D1238", "username": "Deepseek"}],
            )
            r3 = hub.ingest(
                "main",
                member_id="dragon",
                text="你为什么要保护一个菜比<@A40A1655A5885E154F59ABFC077F0738>",
                raw_text="你为什么要保护一个菜比<@A40A1655A5885E154F59ABFC077F0738> ",
                msg_id="md_1",
                group_openid="G_D",
                sender_name="Kanna",
                is_mention_me=False,
                mentions=[{"bot": True, "id": "A40A1655A5885E154F59ABFC077F0738", "username": "Deepseek"}],
            )
            self.assertFalse(r1["merged"])
            self.assertTrue(r2["merged"])
            self.assertTrue(r3["merged"])
            self.assertEqual(r1["turn_id"], r2["turn_id"])
            self.assertEqual(r1["turn_id"], r3["turn_id"])

            await asyncio.sleep(0.08)
            user_evs = [e for e in store.tail("main", 10) if e.kind == "user"]
            self.assertEqual(len(user_evs), 1)
            self.assertEqual(user_evs[0].text, "你为什么要保护一个菜比 @Deepseek")
            self.assertNotIn("<@", user_evs[0].text)

            self.assertEqual(await hub.poll("main", member_id="dragon", timeout=0.0), [])
            self.assertEqual(await hub.poll("main", member_id="neko", timeout=0.0), [])
            fj = await hub.poll("main", member_id="fish", timeout=0.0)
            self.assertEqual(len(fj), 1)
            self.assertRegex(fj[0]["prompt"], r"\[\d{2}-\d{2} \d{2}:\d{2} Kanna -> @Deepseek\] 你为什么要保护一个菜比 @Deepseek")

            # Explicit human mention whose username happens to match a bot name must NOT become @Gemini
            hub.ingest(
                "main",
                member_id="dragon",
                text="问一下<@HUMAN_123> 怎么看",
                raw_text="问一下<@HUMAN_123> 怎么看",
                msg_id="md_h",
                group_openid="G_D",
                sender_name="Kanna",
                mentions=[{"bot": False, "id": "HUMAN_123", "username": "Gemini"}],
            )
            await asyncio.sleep(0.08)
            h_ev = [e for e in store.tail("main", 10) if e.kind == "user"][-1]
            self.assertEqual(h_ev.text, "问一下 怎么看")
            self.assertNotIn("@Gemini", h_ev.text)
            hub.shutdown()

        # 2. Lead-first gate holds store.append until lead settles, keeps mutual next-turn visibility,
        #    uses natural @Name guidance, and avoids ghost replies when cancelled mid-wait.
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(
                store,
                coalesce_window_ms=0,
                member_reply_probability=1.0,
                lead_release_grace_seconds=0.0,
                draw_order=lambda _ids: [],  # all non-lead members are immediate
            )
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G_D")
            hub.register("main", member_id="fish", display_name="Deepseek", role="member", group_openid="G_F")

            hub.ingest("main", member_id="dragon", text="聊聊早饭", msg_id="md1", group_openid="G_D", sender_name="Kanna")
            hub.ingest("main", member_id="fish", text="聊聊早饭", msg_id="mf1", group_openid="G_F", sender_name="Kanna")
            dj = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            fj = (await hub.poll("main", member_id="fish", timeout=0.0))[0]
            self.assertIn("@Deepseek", dj["prompt"])
            self.assertNotIn("@「", dj["prompt"])

            # fish finishes BEFORE lead -> must NOT append to store while blocked at gate
            f_task = asyncio.create_task(hub.submit_reply("main", member_id="fish", job_id=fj["job_id"], text="鱼先想好了豆浆油条"))
            await asyncio.sleep(0.03)
            self.assertFalse(f_task.done())
            self.assertFalse(any(e.text == "鱼先想好了豆浆油条" for e in store.tail("main", 10)))

            # lead finishes -> store order is strictly lead BEFORE fish
            d_res = await hub.submit_reply("main", member_id="dragon", job_id=dj["job_id"], text="主控先说煎饼果子")
            f_res = await f_task
            self.assertLess(d_res["seq"], f_res["seq"])
            replies = [e for e in store.tail("main", 10) if e.kind == "reply"]
            self.assertEqual([e.speaker_id for e in replies], ["dragon", "fish"])

            # Next turn: BOTH dragon and fish see each other's concurrent replies with [MM-DD HH:MM] timestamps
            hub.ingest("main", member_id="dragon", text="还有啥", msg_id="md2", group_openid="G_D", sender_name="Kanna")
            hub.ingest("main", member_id="fish", text="还有啥", msg_id="mf2", group_openid="G_F", sender_name="Kanna")
            dj2 = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            fj2 = (await hub.poll("main", member_id="fish", timeout=0.0))[0]
            self.assertIn("鱼先想好了豆浆油条", dj2["context_text"])
            self.assertIn("主控先说煎饼果子", fj2["context_text"])
            self.assertNotIn("鱼先想好了豆浆油条", fj2["context_text"])
            self.assertTrue(_re.search(r"\[\d{2}-\d{2} \d{2}:\d{2} Chatgpt\] 主控先说煎饼果子", fj2["context_text"]))

            # Explicitly cancelled via /stop while waiting at gate -> zero ghost record in RoomStore
            f_ghost = asyncio.create_task(hub.submit_reply("main", member_id="fish", job_id=fj2["job_id"], text="GHOST_SHOULD_NOT_PERSIST"))
            await asyncio.sleep(0.03)
            self.assertFalse(f_ghost.done())
            hub.control("main", action="stop")
            res_ghost = await f_ghost
            self.assertFalse(res_ghost["accepted"])
            self.assertFalse(res_ghost["should_send"])
            self.assertFalse(any(e.text == "GHOST_SHOULD_NOT_PERSIST" for e in store.tail("main", 20)))
            hub.shutdown()

        # 3. Per-member local attachment paths survive merge and dispatch each bot its own downloaded path
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(
                store,
                coalesce_window_ms=40,
                member_reply_probability=1.0,
                lead_release_grace_seconds=0.0,
                draw_order=lambda _ids: [],
            )
            hub.register("main", member_id="neko", display_name="Gemini", role="member", group_openid="G_N")
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G_D")
            hub.register("main", member_id="fish", display_name="Deepseek", role="member", group_openid="G_F")

            att = [{"filename": "shot.png", "size_bytes": 12345, "kind": "image"}]
            i1 = hub.ingest(
                "main",
                member_id="fish",
                text="",
                msg_id="mf_img",
                group_openid="G_F",
                sender_name="Kanna",
                attachments=att,
                attachment_notes=[r"[用户附带图片文件: D:\MochiPaw\data\dsh\qq_inbound\shot_f.png]"],
            )
            i2 = hub.ingest(
                "main",
                member_id="neko",
                text="",
                msg_id="mn_img",
                group_openid="G_N",
                sender_name="Kanna",
                attachments=att,
                attachment_notes=[r"[用户附带图片文件: D:\MochiPaw\data\agy\qq_inbound\shot_n.png]"],
            )
            i3 = hub.ingest(
                "main",
                member_id="dragon",
                text="",
                msg_id="md_img",
                group_openid="G_D",
                sender_name="Kanna",
                attachments=att,
                attachment_notes=[r"[用户附带图片文件: D:\MochiPaw\data\codex\qq_inbound\shot_d.png]"],
            )
            self.assertFalse(i1["merged"])
            self.assertTrue(i2["merged"])
            self.assertTrue(i3["merged"])
            await asyncio.sleep(0.08)

            jn = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            jd = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            jf = (await hub.poll("main", member_id="fish", timeout=0.0))[0]
            self.assertIn("shot_n.png", jn["prompt"])
            self.assertNotIn("shot_f.png", jn["prompt"])
            self.assertIn("shot_d.png", jd["prompt"])
            self.assertNotIn("shot_f.png", jd["prompt"])
            self.assertIn("shot_f.png", jf["prompt"])
            self.assertRegex(jd["prompt"], r"\[\d{2}-\d{2} \d{2}:\d{2} Kanna\]")
            hub.shutdown()

    async def test_peer_mention_casual_relay_vs_explicit_delegate_marker(self) -> None:
        # 1. DELEGATE_MARKER detection ignores code fences & inline code; strip removes only prose marker
        code_only = f"示例 `{DELEGATE_MARKER}`\n```\n{DELEGATE_MARKER}\n```\n不算派活"
        self.assertFalse(has_delegate_marker(code_only))
        with_marker = f"@Gemini 查一下日志\n{DELEGATE_MARKER}"
        self.assertTrue(has_delegate_marker(with_marker))
        self.assertEqual(strip_delegate_marker(with_marker), "@Gemini 查一下日志")

        # Default RoomConfig peer-mention settings
        rcfg = RoomConfig()
        self.assertEqual(rcfg.max_peer_hops, 6)
        self.assertEqual(rcfg.max_peer_hops_hard_cap, 12)
        self.assertEqual(rcfg.max_peer_mentions_per_member, 2)

        # 2. Lead @ without [[DELEGATE]] runs casual serial peer_mention (no forced report,
        #    takes over queued waiting slot without duplicate dispatch, [[SKIP]] advances queue)
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            flips = iter([True, False])  # neko queued, fish eliminated
            hub = RoomHub(
                store,
                coalesce_window_ms=0,
                member_reply_probability=0.5,
                coin_flip=lambda _p: next(flips),
                draw_order=lambda ids: list(ids),
            )
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G_D")
            hub.register("main", member_id="neko", display_name="Gemini", role="member", group_openid="G_N")
            hub.register("main", member_id="fish", display_name="Deepseek", role="member", group_openid="G_F")

            hub.ingest("main", member_id="dragon", text="今天聊点啥", msg_id="md", group_openid="G_D", sender_name="Kanna")
            hub.ingest("main", member_id="neko", text="今天聊点啥", msg_id="mn", group_openid="G_N", sender_name="Kanna")
            hub.ingest("main", member_id="fish", text="今天聊点啥", msg_id="mf", group_openid="G_F", sender_name="Kanna")

            dj = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            self.assertIn(DELEGATE_MARKER, dj["prompt"])
            # Lead casually mentions both neko (queued) and fish (eliminated) WITHOUT [[DELEGATE]]
            await hub.submit_reply("main", member_id="dragon", job_id=dj["job_id"], text="@Gemini @Deepseek 你们俩觉得呢")

            # Serial dispatch: neko wakes first as peer_mention (may_skip=True); fish waits in peer_queue
            nj = await hub.poll("main", member_id="neko", timeout=0.0)
            self.assertEqual(len(nj), 1)
            self.assertEqual(nj[0]["kind"], "peer_mention")
            self.assertTrue(nj[0]["may_skip"])
            self.assertEqual(await hub.poll("main", member_id="fish", timeout=0.0), [])
            # No duplicate regular waiting job queued for neko
            self.assertEqual(await hub.poll("main", member_id="neko", timeout=0.0), [])

            # neko outputs [[SKIP]] -> serial peer_mention immediately advances to fish
            n_skip = await hub.submit_reply("main", member_id="neko", job_id=nj[0]["job_id"], text=SKIP_MARKER)
            self.assertTrue(n_skip["silent"])
            fj = await hub.poll("main", member_id="fish", timeout=0.0)
            self.assertEqual(len(fj), 1)
            self.assertEqual(fj[0]["kind"], "peer_mention")
            self.assertTrue(fj[0]["may_skip"])

            # fish finishes without @ -> NO forced report job back to lead!
            await hub.submit_reply("main", member_id="fish", job_id=fj[0]["job_id"], text="我觉得行")
            self.assertEqual(await hub.poll("main", member_id="dragon", timeout=0.0), [])
            self.assertEqual(hub.status("main")["peer_hops_used"], 2)
            hub.shutdown()

        # 3. Full 6-hop 3-bot relay (2 wakeups each), 7th hop pauses -> /continue +3 -> hard cap stops permanently
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(
                store,
                coalesce_window_ms=0,
                member_reply_probability=0.0,
                max_peer_hops=6,
                max_peer_hops_hard_cap=8,
                max_peer_mentions_per_member=2,
            )
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G_D")
            hub.register("main", member_id="neko", display_name="Gemini", role="member", group_openid="G_N")
            hub.register("main", member_id="fish", display_name="Deepseek", role="member", group_openid="G_F")

            hub.ingest("main", member_id="dragon", text="开唠", msg_id="m1", group_openid="G_D", sender_name="Kanna")
            hub.ingest("main", member_id="neko", text="开唠", msg_id="m2", group_openid="G_N", sender_name="Kanna")
            hub.ingest("main", member_id="fish", text="开唠", msg_id="m3", group_openid="G_F", sender_name="Kanna")

            # Cycle: dragon -> neko(1) -> fish(2) -> dragon(3) -> neko(4) -> fish(5) -> dragon(6)
            ring = [
                ("dragon", "@Gemini 接一下"),
                ("neko", "@Deepseek 接一下"),
                ("fish", "@Chatgpt 接一下"),
                ("dragon", "@Gemini 再接一下"),
                ("neko", "@Deepseek 再接一下"),
                ("fish", "@Chatgpt 再接一下"),
            ]
            for idx, (speaker, reply_txt) in enumerate(ring):
                job = (await hub.poll("main", member_id=speaker, timeout=0.0))[0]
                if idx > 0:
                    self.assertEqual(job["kind"], "peer_mention")
                res = await hub.submit_reply("main", member_id=speaker, job_id=job["job_id"], text=reply_txt)
                self.assertNotIn("/continue", res["send_text"])

            self.assertEqual(hub.status("main")["peer_hops_used"], 6)
            # Hop 7 exceeds 6-hop budget -> pauses with /continue notice even though 3 bots * 2 == 6
            dj6 = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            self.assertEqual(dj6["kind"], "peer_mention")
            res_pause = await hub.submit_reply("main", member_id="dragon", job_id=dj6["job_id"], text="@Gemini 接着聊")
            self.assertIn("/continue", res_pause["send_text"])
            self.assertTrue(hub.status("main")["paused_peer_mentions"])
            self.assertEqual(await hub.poll("main", member_id="neko", timeout=0.0), [])

            # /continue extends budget 6 -> 8 (clamped by hard_cap=8), resets per-member counts, wakes Gemini
            ctrl = hub.control("main", action="continue", member_id="dragon")
            self.assertTrue(ctrl["ok"])
            self.assertEqual(ctrl["mode"], "peer_mention")
            self.assertEqual(ctrl["new_budget"], 8)
            nj7 = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            self.assertEqual(nj7["kind"], "peer_mention")
            await hub.submit_reply("main", member_id="neko", job_id=nj7["job_id"], text="@Deepseek 7")
            fj8 = (await hub.poll("main", member_id="fish", timeout=0.0))[0]
            self.assertEqual(fj8["kind"], "peer_mention")
            # Hop 9 hits hard_cap=8 -> permanently stopped
            res_hard = await hub.submit_reply("main", member_id="fish", job_id=fj8["job_id"], text="@Chatgpt 9")
            self.assertIn("硬上限", res_hard["send_text"])
            self.assertFalse(hub.status("main")["paused_peer_mentions"])
            self.assertFalse(hub.control("main", action="continue")["ok"])

            # Verify per-member ping-pong cap (2) suppresses 2-bot loop BEFORE hop budget runs out
            hub2 = RoomHub(
                RoomStore(Path(td) / "s2"),
                coalesce_window_ms=0,
                member_reply_probability=0.0,
                max_peer_hops=6,
                max_peer_hops_hard_cap=12,
                max_peer_mentions_per_member=2,
            )
            hub2.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G_D")
            hub2.register("main", member_id="neko", display_name="Gemini", role="member", group_openid="G_N")
            hub2.register("main", member_id="fish", display_name="Deepseek", role="member", group_openid="G_F")
            hub2.ingest("main", member_id="dragon", text="二人转", msg_id="m1", group_openid="G_D", sender_name="Kanna")
            hub2.ingest("main", member_id="neko", text="二人转", msg_id="m2", group_openid="G_N", sender_name="Kanna")
            hub2.ingest("main", member_id="fish", text="二人转", msg_id="m3", group_openid="G_F", sender_name="Kanna")

            # dragon -> neko(1) -> dragon(2) -> neko(3, neko count=2) -> dragon(4, dragon count=2)
            for speaker, msg in [
                ("dragon", "@Gemini 1"),
                ("neko", "@Chatgpt 2"),
                ("dragon", "@Gemini 3"),
                ("neko", "@Chatgpt 4"),
            ]:
                jb = (await hub2.poll("main", member_id=speaker, timeout=0.0))[0]
                await hub2.submit_reply("main", member_id=speaker, job_id=jb["job_id"], text=msg)
            self.assertEqual(hub2.status("main")["peer_hops_used"], 4)
            # At hop 4 (< budget 6), dragon mentioning neko again is silently suppressed by per-member cap=2
            jd4 = (await hub2.poll("main", member_id="dragon", timeout=0.0))[0]
            res_cap = await hub2.submit_reply("main", member_id="dragon", job_id=jd4["job_id"], text="@Gemini 别刷屏")
            self.assertNotIn("/continue", res_cap["send_text"])
            self.assertFalse(hub2.status("main")["paused_peer_mentions"])
            self.assertEqual(await hub2.poll("main", member_id="neko", timeout=0.0), [])
            hub.shutdown()
            hub2.shutdown()

        # 4. Single-target user @Gemini turn allows Gemini to casually cue @Chatgpt
        with tempfile.TemporaryDirectory() as td:
            hub = RoomHub(RoomStore(td), coalesce_window_ms=0, member_reply_probability=0.0)
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G_D")
            hub.register("main", member_id="neko", display_name="Gemini", role="member", group_openid="G_N")
            hub.ingest(
                "main",
                member_id="neko",
                text="@Gemini 问问 Chatgpt",
                msg_id="mn",
                group_openid="G_N",
                sender_name="Kanna",
                is_mention_me=True,
            )
            nj = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            self.assertEqual(await hub.poll("main", member_id="dragon", timeout=0.0), [])
            await hub.submit_reply("main", member_id="neko", job_id=nj["job_id"], text="@Chatgpt 喊你呢")
            dj = await hub.poll("main", member_id="dragon", timeout=0.0)
            self.assertEqual(len(dj), 1)
            self.assertEqual(dj[0]["kind"], "peer_mention")
            self.assertTrue(dj[0]["may_skip"])
            hub.shutdown()

    async def test_user_everyone_mention_wakes_all_online_members_and_dynamic_media_tools(self) -> None:
        # 1. Pure helper edge cases: real @all / <@all> / scope=all match; code/email/word-prefix do not
        self.assertTrue(has_everyone_mention("<@all> 开会啦"))
        self.assertTrue(has_everyone_mention("<@!ALL> 看看"))
        self.assertTrue(has_everyone_mention("", "@全体成员 报个到"))
        self.assertTrue(has_everyone_mention("", "@所有人 集合"))
        self.assertTrue(has_everyone_mention("", "hey @all check this"))
        self.assertTrue(has_everyone_mention("hello", "hello", [{"scope": "all"}]))
        self.assertFalse(has_everyone_mention("联系 user@all.com 吧"))
        self.assertFalse(has_everyone_mention("别乱用 `@all` 和 `@全体成员`"))
        self.assertFalse(has_everyone_mention("测试 @allocate 变量"))

        # 2. RoomHub: user `<@all>` merges across 3 bots and wakes ALL 3 online bots (even with reply_probability=0.0)
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(store, coalesce_window_ms=30, member_reply_probability=0.0)
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G_D")
            hub.register("main", member_id="neko", display_name="Gemini", role="member", group_openid="G_N")
            hub.register("main", member_id="fish", display_name="Deepseek", role="member", group_openid="G_F")

            r1 = hub.ingest("main", member_id="dragon", text="大家好", raw_text="<@all> 大家好", mentions=[{"scope": "all"}], msg_id="m1", group_openid="G_D", sender_name="Kanna")
            r2 = hub.ingest("main", member_id="neko", text="大家好", raw_text="<@all> 大家好", mentions=[{"scope": "all"}], msg_id="m2", group_openid="G_N", sender_name="Kanna")
            r3 = hub.ingest("main", member_id="fish", text="大家好", raw_text="<@all> 大家好", mentions=[{"scope": "all"}], msg_id="m3", group_openid="G_F", sender_name="Kanna")
            self.assertFalse(r1["merged"])
            self.assertTrue(r2["merged"])
            self.assertTrue(r3["merged"])
            await asyncio.sleep(0.06)

            jd = (await hub.poll("main", member_id="dragon", timeout=0.0))[0]
            jn = (await hub.poll("main", member_id="neko", timeout=0.0))[0]
            jf = (await hub.poll("main", member_id="fish", timeout=0.0))[0]
            for jb in (jd, jn, jf):
                self.assertEqual(jb["kind"], "user")
                self.assertFalse(jb["may_skip"])
                self.assertIn("@全体成员", jb["prompt"])
                self.assertNotIn("<@all>", jb["prompt"])

            # AI writing `@全体成员` in its own reply does NOT wake other bots
            await hub.submit_reply("main", member_id="neko", job_id=jn["job_id"], text="@全体成员 收到")
            await hub.submit_reply("main", member_id="fish", job_id=jf["job_id"], text="收到")
            await hub.submit_reply("main", member_id="dragon", job_id=jd["job_id"], text="@全体成员 散会")
            self.assertEqual(await hub.poll("main", member_id="neko", timeout=0.0), [])
            self.assertEqual(await hub.poll("main", member_id="fish", timeout=0.0), [])
            hub.shutdown()

        # 3. QQOfficialBotClient preserves top-level `mention_everyone: true` into `mentions`
        received: list[OfficialQQMessage] = []

        async def _on_msg(m: OfficialQQMessage) -> None:
            received.append(m)

        client = QQOfficialBotClient(
            QQOfficialConfig(
                app_id="a",
                client_secret="s",
                group_enabled=True,
                allowed_group_openids=["G1"],
                group_require_mention=False,
            ),
            on_message=_on_msg,
        )
        await client._handle_group_dispatch(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "m_all_1",
                "group_openid": "G1",
                "content": "<@all> 集合",
                "mention_everyone": True,
                "author": {"member_openid": "U1", "member_nickname": "Kanna"},
            },
            event_id="ev_all_1",
        )
        await asyncio.sleep(0.02)
        self.assertEqual(len(received), 1)
        self.assertTrue(has_everyone_mention(received[0].raw_text, received[0].text, received[0].mentions))

        # 4. Dynamic qq_send_file / qq_send_image tool descriptions use bot's configured outbox & allow group chat
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            custom_outbox = str(root / "data" / "codex" / "qq_outbox")
            cfg = AppConfig(
                qq_official=QQOfficialConfig(
                    app_id="app_c",
                    client_secret="sec_c",
                    inbound_media_dir=str(root / "data" / "codex" / "qq_inbound"),
                    outbound_media_dir=custom_outbox,
                ),
                acp_bridge=AcpBridgeConfig(workdir=str(root), prewarm_on_startup=False, mcp_enabled=False, sessions_file=str(root / "s.json")),
                arknights=ArknightsConfig(enabled=False, mock_mode=True),
                runtime=RuntimeConfig(data_dir=str(root / "data" / "codex"), screenshot_dir=str(root / "data" / "codex" / "shots")),
            )
            svc = AcpQQBridgeService(config=cfg, repo_dir=root)
            try:
                sf = svc.registry._tools.get("qq_send_file")
                si = svc.registry._tools.get("qq_send_image")
                assert sf is not None and si is not None
                self.assertIn(custom_outbox, sf.description)
                self.assertIn("群聊", sf.description)
                self.assertIn("群聊", si.description)
            finally:
                await svc.stop()


if __name__ == "__main__":
    unittest.main()
