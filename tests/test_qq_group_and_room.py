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
    has_need_decision_marker,
    parse_vote_target,
    plan_turn,
    resolve_user_explicit_mentions,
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
        self.assertEqual(default_cfg.group_passive_reply_window_seconds, 280)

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
            QQOfficialConfig(group_enabled=True, group_require_mention=True),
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
                            text="/status",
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

            # Same member_id + DIFFERENT msg_id -> MUST NOT merge
            r_again = hub.ingest("r1", member_id="neko", text="今晚 吃火锅", msg_id="mn2", now_monotonic=102.5)
            self.assertFalse(r_again["merged"])
            self.assertNotEqual(r_again["turn_id"], r1["turn_id"])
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
            # Lead delegates to queued dragon (takeover) AND eliminated fish (force wake)
            await hub.submit_reply("r1", member_id="neko", job_id=nj["job_id"], text="请 @「白龙娘」 查日志，请 @大肥鱼 复核配置")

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
                n_res = await hub.submit_reply("r1", member_id="neko", job_id=nj["job_id"], text=f"第{r}轮 @白龙娘")
                self.assertNotIn("/continue", n_res["send_text"])
                dj = (await hub.poll("r1", member_id="dragon", timeout=0.0))[0]
                self.assertEqual(dj["delegation_round"], r)
                await hub.submit_reply("r1", member_id="dragon", job_id=dj["job_id"], text=f"完成{r}")

            # Round 4 hits default budget 3 -> paused with /continue hint
            nj4 = (await hub.poll("r1", member_id="neko", timeout=0.0))[0]
            n_res4 = await hub.submit_reply("r1", member_id="neko", job_id=nj4["job_id"], text="第4轮 @白龙娘")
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
            await hub.submit_reply("r1", member_id="neko", job_id=nj5["job_id"], text="第5轮 @白龙娘")
            dj5 = (await hub.poll("r1", member_id="dragon", timeout=0.0))[0]
            self.assertEqual(dj5["delegation_round"], 5)
            await hub.submit_reply("r1", member_id="dragon", job_id=dj5["job_id"], text="完成5")

            # Round 6 hits hard cap 5 -> permanently stopped, no /continue
            nj6 = (await hub.poll("r1", member_id="neko", timeout=0.0))[0]
            n_res6 = await hub.submit_reply("r1", member_id="neko", job_id=nj6["job_id"], text="第6轮 @白龙娘")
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
            await hub.submit_reply("r1", member_id="neko", job_id=nj["job_id"], text="@白龙娘 @大肥鱼 @隐身 各报一句")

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

        cfg = QQOfficialConfig(app_id="a1", client_secret="s1", group_enabled=True, group_require_mention=False)
        bot = QQOfficialBotClient(config=cfg, on_message=_on_msg, on_ready=_on_ready)
        await bot._handle_dispatch("READY", {"session_id": "s1", "user": {"id": "13612624049942154247", "username": "Gemini"}})
        await asyncio.wait_for(ready_called.wait(), timeout=2.0)

        await bot._handle_dispatch(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "msg_at_me",
                "group_openid": "G1",
                "author": {"member_openid": "USER_1", "member_nickname": "Kanna", "bot": False},
                "content": "<@6518378DAA509A4558CFC598E92FAE75> 说句话来",
                "mentions": [
                    {
                        "bot": True,
                        "id": "6518378DAA509A4558CFC598E92FAE75",
                        "is_you": True,
                        "member_nickname": "Gemini",
                        "member_openid": "6518378DAA509A4558CFC598E92FAE75",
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
                "author": {"member_openid": "USER_1", "member_nickname": "Kanna", "bot": False},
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
                "id": "6518378DAA509A4558CFC598E92FAE75",
                "is_you": False,
                "member_nickname": "Gemini",
                "member_openid": "6518378DAA509A4558CFC598E92FAE75",
                "username": "Gemini",
            }
        ]
        self.assertEqual(
            resolve_user_explicit_mentions("<@6518378DAA509A4558CFC598E92FAE75> 说句话来", "说句话来", bot_mentions, set(), members),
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
                raw_text="<@6518378DAA509A4558CFC598E92FAE75> 说句话来",
                msg_id="md1",
                group_openid="G_D",
                sender_name="Kanna",
                is_mention_me=False,
                mentions=bot_mentions,
            )
            self.assertEqual(await hub.poll("main", member_id="fish", timeout=0.0), [])
            self.assertEqual(await hub.poll("main", member_id="dragon", timeout=0.0), [])
            nj = await hub.poll("main", member_id="neko", timeout=0.0)
            self.assertEqual(len(nj), 1)
            self.assertEqual(nj[0]["kind"], "user")


if __name__ == "__main__":
    unittest.main()
