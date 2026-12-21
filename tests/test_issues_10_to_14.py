from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from mochipaw.bot.qq_official import QQOfficialBotClient, _extract_qq_quote_meta
from mochipaw.bridge.acp_runner import AcpRunner
from mochipaw.config import AcpBridgeConfig, QQOfficialConfig
from mochipaw.room.hub import RoomHub, is_resume_discussion_request
from mochipaw.room.store import RoomStore
from mochipaw.room.valves import DISCUSS_MARKER, SKIP_MARKER


class _MockQQSeqAndFallbackServer:
    """Thread-safe mock QQ Open Platform HTTP server for Issue #11 testing."""

    def __init__(
        self,
        *,
        preused_seqs: dict[str, set[int]] | None = None,
        reject_active_40034105: bool = False,
        reject_all_passive_40054005: bool = False,
        reject_native_markdown: bool = False,
    ) -> None:
        self.preused_seqs: dict[str, set[int]] = {
            k: set(v) for k, v in (preused_seqs or {}).items()
        }
        self.reject_active_40034105 = reject_active_40034105
        self.reject_all_passive_40054005 = reject_all_passive_40054005
        self.reject_native_markdown = reject_native_markdown
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.uploaded_files: list[dict[str, Any]] = []
        self.stream_frames: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0
        self._msg_counter = 0

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def _reply(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

                if self.path == "/app/getAppAccessToken":
                    self._reply(200, {"access_token": "SECRET_TEST_TOKEN_XYZ", "expires_in": 7200})
                    return

                if self.path.endswith("/files"):
                    with outer.lock:
                        outer.uploaded_files.append(data)
                    self._reply(200, {"file_info": "mock_file_info_11"})
                    return

                if self.path.endswith("/stream_messages"):
                    with outer.lock:
                        outer.stream_frames.append(data)
                    self._reply(200, {"id": "stream_id_1"})
                    return

                if self.path.endswith("/messages"):
                    with outer.lock:
                        outer.requests.append({"path": self.path, "payload": data})
                        msg_id = str(data.get("msg_id") or "")
                        msg_seq = data.get("msg_seq")
                        msg_type = data.get("msg_type")

                        if outer.reject_native_markdown and msg_type == 2:
                            self._reply(403, {"code": 11253, "message": "ErrorCheckAppPrivilegeNotPass: no markdown permission"})
                            return

                        if msg_id:
                            if outer.reject_all_passive_40054005:
                                self._reply(400, {"code": 40054005, "message": "消息被去重，请检查请求msgseq"})
                                return
                            used = outer.preused_seqs.setdefault(msg_id, set())
                            if msg_seq in used:
                                self._reply(400, {"code": 40054005, "message": "消息被去重，请检查请求msgseq"})
                                return
                            if isinstance(msg_seq, int):
                                used.add(msg_seq)
                        elif outer.reject_active_40034105:
                            self._reply(
                                400,
                                {
                                    "code": 40034105,
                                    "message": '消息发送失败，群聊主动消息需要群主在群机器人资料卡中打开"机器人主动在群聊内发言"开关',
                                },
                            )
                            return

                        outer._msg_counter += 1
                        mid_out = f"qq_sent_{outer._msg_counter}"
                        self._reply(200, {"id": mid_out, "ext_info": {"ref_idx": f"idx_sent_{outer._msg_counter}"}})
                        return

                self._reply(404, {"error": f"unknown {self.path}"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


class _MemoryLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record.getMessage())


class Issues10To14Tests(unittest.IsolatedAsyncioTestCase):
    async def test_issue11_msg_seq_persistence_concurrent_dedup_retry_and_no_image_misconversion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            seq_store = Path(td) / "qq_msg_seq.json"

            # 1. Multi-round concurrent sends + restart persistence + dedup retry on pre-used seq=1
            srv = _MockQQSeqAndFallbackServer(
                preused_seqs={"m_round": {1}},
                reject_active_40034105=True,
                reject_native_markdown=False,
            )
            srv.start()
            try:
                cfg = QQOfficialConfig(
                    app_id="1001",
                    client_secret="SUPER_SECRET_QQ_KEY",
                    markdown_mode="auto",
                    group_enabled=True,
                    group_allow_active_fallback=True,
                    api_base_url=f"http://127.0.0.1:{srv.port}",
                    token_url=f"http://127.0.0.1:{srv.port}/app/getAppAccessToken",
                )
                client1 = QQOfficialBotClient(cfg, on_message=lambda _m: asyncio.sleep(0), msg_seq_store_path=seq_store)
                try:
                    # First send hits pre-used seq=1 -> 40054005 dedup -> retries passive with jumped seq -> succeeds!
                    fmt1 = await client1.send_c2c_markdown(
                        "U1",
                        "### 第三轮讨论结论\n- 正常纯文本回复，不应误转成图片",
                        reply_msg_id="m_round",
                        group_openid="G1",
                    )
                    self.assertEqual(fmt1, "native")
                    self.assertEqual(len(srv.uploaded_files), 0)
                    self.assertEqual(client1.last_sent_msg_meta.get("id"), "qq_sent_1")
                    self.assertEqual(client1.last_sent_msg_meta.get("msg_idx"), "idx_sent_1")

                    # Concurrent sends for the same msg_id receive strictly increasing distinct msg_seq
                    fmts = await asyncio.gather(
                        client1.send_c2c_markdown("U1", "并发回复 A", reply_msg_id="m_round", group_openid="G1"),
                        client1.send_c2c_markdown("U1", "并发回复 B", reply_msg_id="m_round", group_openid="G1"),
                        client1.send_c2c_markdown("U1", "并发回复 C", reply_msg_id="m_round", group_openid="G1"),
                    )
                    self.assertEqual(fmts, ["native", "native", "native"])
                    self.assertEqual(len(srv.uploaded_files), 0)
                    seqs_after_first = [r["payload"]["msg_seq"] for r in srv.requests[1:]]
                    self.assertEqual(len(seqs_after_first), len(set(seqs_after_first)))
                    self.assertEqual(seqs_after_first, sorted(seqs_after_first))

                    # Same-stream C2C frames keep identical msg_seq across chunks
                    st1 = client1.open_c2c_stream("U1", reply_msg_id="m_stream")
                    assert st1 is not None
                    await st1.update("前半句")
                    await st1.complete("前半句，后半句")
                    self.assertGreaterEqual(len(srv.stream_frames), 2)
                    stream_seqs = {fr["msg_seq"] for fr in srv.stream_frames}
                    self.assertEqual(len(stream_seqs), 1)
                finally:
                    await client1.close()

                # Simulate process restart: new client loads persisted msg_seq store and does NOT reuse old seqs
                client2 = QQOfficialBotClient(cfg, on_message=lambda _m: asyncio.sleep(0), msg_seq_store_path=seq_store)
                try:
                    prev_max = max(srv.preused_seqs["m_round"])
                    fmt_restart = await client2.send_c2c_markdown(
                        "U1",
                        "重启后第四轮正常送达",
                        reply_msg_id="m_round",
                        group_openid="G1",
                    )
                    self.assertEqual(fmt_restart, "native")
                    self.assertEqual(len(srv.uploaded_files), 0)
                    self.assertGreater(srv.requests[-1]["payload"]["msg_seq"], prev_max)
                finally:
                    await client2.close()
            finally:
                srv.stop()

            # 2. Failure path: passive 40054005 exhausted + active 40034105 rejected -> MUST NOT turn into image,
            #    logs distinguish stages and never leak secrets.
            srv_fail = _MockQQSeqAndFallbackServer(
                reject_all_passive_40054005=True,
                reject_active_40034105=True,
                reject_native_markdown=False,
            )
            srv_fail.start()
            mem_log = _MemoryLogHandler()
            qq_logger = logging.getLogger("mochipaw.bot.qq_official")
            qq_logger.addHandler(mem_log)
            try:
                cfg_fail = QQOfficialConfig(
                    app_id="1001",
                    client_secret="SUPER_SECRET_QQ_KEY",
                    markdown_mode="auto",
                    group_enabled=True,
                    group_allow_active_fallback=True,
                    api_base_url=f"http://127.0.0.1:{srv_fail.port}",
                    token_url=f"http://127.0.0.1:{srv_fail.port}/app/getAppAccessToken",
                )
                client_fail = QQOfficialBotClient(cfg_fail, on_message=lambda _m: asyncio.sleep(0))
                try:
                    with self.assertRaises(httpx.HTTPStatusError):
                        await client_fail.send_c2c_markdown(
                            "U1",
                            "## 标题\n- 这段话绝不能在 40034105 后意外转图",
                            reply_msg_id="m_fail",
                            group_openid="G1",
                        )
                    self.assertEqual(len(srv_fail.uploaded_files), 0)
                    joined_logs = "\n".join(mem_log.records)
                    self.assertIn("stage=passive_seq_retry", joined_logs)
                    self.assertIn("stage=passive_failed", joined_logs)
                    self.assertIn("stage=active_fallback_failed", joined_logs)
                    self.assertIn("stage=native_markdown_delivery_failed", joined_logs)
                    self.assertNotIn("SUPER_SECRET_QQ_KEY", joined_logs)
                    self.assertNotIn("SECRET_TEST_TOKEN_XYZ", joined_logs)
                finally:
                    await client_fail.close()
            finally:
                qq_logger.removeHandler(mem_log)
                srv_fail.stop()

            # 3. Active message fallback & Markdown permission image fallback both still work when applicable
            srv_active = _MockQQSeqAndFallbackServer(
                reject_all_passive_40054005=True,
                reject_active_40034105=False,
                reject_native_markdown=True,
            )
            srv_active.start()
            try:
                cfg_act = QQOfficialConfig(
                    app_id="1001",
                    client_secret="sec",
                    markdown_mode="auto",
                    group_enabled=True,
                    group_allow_active_fallback=True,
                    api_base_url=f"http://127.0.0.1:{srv_active.port}",
                    token_url=f"http://127.0.0.1:{srv_active.port}/app/getAppAccessToken",
                )
                client_act = QQOfficialBotClient(cfg_act, on_message=lambda _m: asyncio.sleep(0))
                try:
                    used = await client_act.send_c2c_markdown(
                        "U1",
                        "## 战报\n| 关卡 | 结果 |\n| --- | --- |\n| 1-7 | 通过 |",
                        reply_msg_id="m_active_img",
                        group_openid="G1",
                    )
                    self.assertEqual(used, "image")
                    self.assertEqual(len(srv_active.uploaded_files), 1)
                finally:
                    await client_act.close()
            finally:
                srv_active.stop()

    async def test_issue10_and_12_live_room_state_lead_switch_quote_context_and_prompt_guidance(self) -> None:
        # 1. Verify QQ inbound quote metadata extraction without guessing
        extracted = _extract_qq_quote_meta(
            {
                "message_scene": {"source": "default", "ext": ["msg_idx=idx_2", "ref_msg_idx=idx_1"]},
                "message_reference": {"message_id": "mid_1"},
            }
        )
        self.assertEqual(extracted["msg_idx"], "idx_2")
        self.assertEqual(extracted["ref_msg_idx"], "idx_1")
        self.assertEqual(extracted["ref_msg_id"], "mid_1")

        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(Path(td) / "rooms")
            hub = RoomHub(store, coalesce_window_ms=0, member_reply_probability=1.0)
            hub.register("room_a", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G1")
            hub.register("room_a", member_id="neko", display_name="Gemini", role="member", group_openid="G1")
            hub.register("room_a", member_id="fish", display_name="Deepseek", role="member", group_openid="G1")

            hub.register("room_b", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G2")
            hub.register("room_b", member_id="neko", display_name="Gemini", role="member", group_openid="G2")

            # Turn 1: user message with msg_id/msg_idx, Chatgpt replies and records sent QQ msg_id/idx
            hub.ingest(
                "room_a",
                member_id="dragon",
                text="主控提 issue",
                msg_id="u_m1",
                msg_idx="u_idx_1",
                group_openid="G1",
                sender_openid="U1",
                sender_name="Kanna",
            )
            dj1 = await hub.poll("room_a", member_id="dragon", timeout=0.2)
            self.assertEqual(len(dj1), 1)
            p_d1 = dj1[0]["prompt"]
            self.assertIn("[房间状态: 主控=Chatgpt | 你=Chatgpt(主控) | 在线=Chatgpt(主控), Gemini, Deepseek]", p_d1)
            # Issue #12 prompt guidance present
            self.assertIn("结合当前主控和自己的身份判断任务归属", p_d1)
            self.assertIn("不要专门发“收到”“我不参与”或“我不会重复操作”", p_d1)

            r_d1 = await hub.submit_reply(
                "room_a",
                member_id="dragon",
                job_id=dj1[0]["job_id"],
                text="好的，我来提交这个 issue。",
            )
            self.assertTrue(r_d1["accepted"])
            # Record QQ outbound msg_id/idx for bot reply so later quote resolves to Chatgpt
            rec = hub.control(
                "room_a",
                action="record_sent_msg",
                member_id="dragon",
                seq=int(r_d1["seq"]),
                qq_msg_id="bot_qq_mid_1",
                qq_msg_idx="bot_qq_idx_1",
            )
            self.assertTrue(rec["ok"])

            # Non-lead member with may_skip=True skips silently without chatter (Issue #12)
            nj1 = await hub.poll("room_a", member_id="neko", timeout=0.2)
            if nj1:
                self.assertTrue(nj1[0]["may_skip"])
                self.assertIn("[房间状态: 主控=Chatgpt | 你=Gemini(成员)", nj1[0]["prompt"])
                r_skip = await hub.submit_reply("room_a", member_id="neko", job_id=nj1[0]["job_id"], text=SKIP_MARKER)
                self.assertTrue(r_skip["silent"])
                self.assertFalse(r_skip["should_send"])

            # 2. Manual set_lead -> takes effect IMMEDIATELY on next turn without resetting sessions!
            hub.control("room_a", action="set_lead", target="Gemini")
            hub.ingest(
                "room_a",
                member_id="neko",
                text="@Chatgpt 主持是你？",
                raw_text="@Chatgpt 主持是你？",
                msg_id="u_m2",
                msg_idx="u_idx_2",
                ref_msg_idx="bot_qq_idx_1",
                group_openid="G1",
                sender_openid="U1",
                sender_name="Kanna",
            )
            dj2 = await hub.poll("room_a", member_id="dragon", timeout=0.2)
            self.assertEqual(len(dj2), 1)
            p_d2 = dj2[0]["prompt"]
            self.assertIn("[房间状态: 主控=Gemini | 你=Chatgpt(成员) | 在线=Chatgpt, Gemini(主控), Deepseek]", p_d2)
            self.assertIn("Kanna -> @Chatgpt]", p_d2)
            self.assertIn('[引用 Chatgpt: "好的，我来提交这个 issue。"]', p_d2)

            # 3. Missing quote reference -> NEVER guesses; cross-room ref_msg_idx -> NEVER leaks across rooms
            hub.ingest(
                "room_b",
                member_id="dragon",
                text="这句什么意思",
                msg_id="b_m1",
                ref_msg_idx="bot_qq_idx_1",  # exists ONLY in room_a!
                group_openid="G2",
                sender_openid="U1",
                sender_name="Kanna",
            )
            db1 = await hub.poll("room_b", member_id="dragon", timeout=0.2)
            self.assertEqual(len(db1), 1)
            self.assertNotIn("[引用", db1[0]["prompt"])
            self.assertIn("[房间状态: 主控=Chatgpt | 你=Chatgpt(主控)", db1[0]["prompt"])

    async def test_issue14_late_timeout_rejection_moderator_retry_pause_and_acp_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(Path(td) / "rooms")
            hub = RoomHub(
                store,
                coalesce_window_ms=0,
                member_reply_probability=0.0,
                discussion_member_timeout_seconds=0.03,
            )
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G1")
            hub.register("main", member_id="neko", display_name="Gemini", role="member", group_openid="G1")
            hub.register("main", member_id="fish", display_name="Deepseek", role="member", group_openid="G1")

            # Start discussion round 1
            hub.ingest("main", member_id="dragon", text="开个讨论", msg_id="m_t1", group_openid="G1", sender_openid="U1", sender_name="Kanna")
            dj = await hub.poll("main", member_id="dragon", timeout=0.2)
            await hub.submit_reply(
                "main",
                member_id="dragon",
                job_id=dj[0]["job_id"],
                text=f"@Gemini @Deepseek 第一轮评审\n{DISCUSS_MARKER}",
            )
            nj1 = await hub.poll("main", member_id="neko", timeout=0.2)
            fj1 = await hub.poll("main", member_id="fish", timeout=0.2)
            self.assertEqual(nj1[0]["kind"], "discuss")
            self.assertEqual(fj1[0]["kind"], "discuss")

            # fish answers on time; neko holds job until 30ms timeout expires
            r_fish = await hub.submit_reply("main", member_id="fish", job_id=fj1[0]["job_id"], text="鱼的第一轮结论")
            self.assertTrue(r_fish["accepted"])
            await asyncio.sleep(0.08)

            # Moderator receives discuss_report after neko timed out
            rep1 = await hub.poll("main", member_id="dragon", timeout=0.2)
            self.assertEqual(len(rep1), 1)
            self.assertEqual(rep1[0]["kind"], "discuss_report")

            # Scenario 1: BEFORE moderator starts round 2, timed-out neko submits late round-1 reply
            late_same_round = await hub.submit_reply(
                "main",
                member_id="neko",
                job_id=nj1[0]["job_id"],
                text="LATE_SAME_ROUND_MUST_BE_REJECTED",
            )
            self.assertFalse(late_same_round["accepted"])
            self.assertFalse(late_same_round["should_send"])
            all_texts = [ev.text for ev in store.tail("main", limit=50)]
            self.assertFalse(any("LATE_SAME_ROUND_MUST_BE_REJECTED" in t for t in all_texts))
            # Moderator must NOT receive a duplicate discuss_report
            self.assertEqual(await hub.poll("main", member_id="dragon", timeout=0.05), [])

            # Moderator starts round 2
            await hub.submit_reply(
                "main",
                member_id="dragon",
                job_id=rep1[0]["job_id"],
                text=f"@Gemini @Deepseek 第二轮继续\n{DISCUSS_MARKER}",
            )
            nj2 = await hub.poll("main", member_id="neko", timeout=0.2)
            fj2 = await hub.poll("main", member_id="fish", timeout=0.2)
            self.assertEqual(nj2[0]["delegation_round"], 2)

            # Scenario 2: Cross-round late reply from round 1 while round 2 is active
            late_cross = await hub.submit_reply(
                "main",
                member_id="neko",
                job_id=nj1[0]["job_id"],
                text="LATE_CROSS_ROUND_MUST_BE_REJECTED",
            )
            self.assertFalse(late_cross["accepted"])
            self.assertFalse(late_cross["should_send"])
            all_texts = [ev.text for ev in store.tail("main", limit=50)]
            self.assertFalse(any("LATE_CROSS_ROUND_MUST_BE_REJECTED" in t for t in all_texts))

            # Valid round-2 replies still trigger discuss_report exactly once
            r_n2 = await hub.submit_reply("main", member_id="neko", job_id=nj2[0]["job_id"], text="猫第二轮有效结论")
            self.assertTrue(r_n2["accepted"])
            r_f2 = await hub.submit_reply("main", member_id="fish", job_id=fj2[0]["job_id"], text="鱼第二轮有效结论")
            self.assertTrue(r_f2["accepted"])

            # Scenario 3: Moderator discuss_report returns empty -> auto-retry ONCE; second failure -> pause with explicit notice
            rep2 = await hub.poll("main", member_id="dragon", timeout=0.2)
            self.assertEqual(len(rep2), 1)
            self.assertEqual(rep2[0]["kind"], "discuss_report")

            res_empty1 = await hub.submit_reply("main", member_id="dragon", job_id=rep2[0]["job_id"], ok=True, text="")
            self.assertFalse(res_empty1["accepted"])
            self.assertTrue(res_empty1.get("retrying"))

            rep2_retry = await hub.poll("main", member_id="dragon", timeout=0.2)
            self.assertEqual(len(rep2_retry), 1)
            self.assertEqual(rep2_retry[0]["kind"], "discuss_report")
            self.assertIn("自动重试第 1 次", rep2_retry[0]["prompt"])

            res_empty2 = await hub.submit_reply("main", member_id="dragon", job_id=rep2_retry[0]["job_id"], ok=False, text="", error="backend error")
            self.assertFalse(res_empty2["accepted"])
            self.assertTrue(res_empty2.get("paused"))
            self.assertTrue(res_empty2.get("should_send"))
            self.assertIn("已暂停讨论", res_empty2.get("send_text", ""))
            # No 2nd retry dispatched
            self.assertEqual(await hub.poll("main", member_id="dragon", timeout=0.05), [])
            hub.shutdown()

        # Protocol-level ACP stopReason="refusal" -> ok=False without text hardcoding
        with tempfile.TemporaryDirectory() as td:
            fake_acp = Path(td) / "fake_refusal_acp.py"
            fake_acp.write_text(
                "\n".join(
                    [
                        "import json, sys",
                        "for line in sys.stdin:",
                        "    obj = json.loads(line)",
                        "    rid = obj.get('id')",
                        "    m = obj.get('method')",
                        "    if m == 'initialize':",
                        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {}}), flush=True)",
                        "    elif m == 'session/new':",
                        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 's_refuse'}}), flush=True)",
                        "    elif m == 'session/prompt':",
                        "        print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'text': '先看一下源码'}}}}), flush=True)",
                        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'refusal'}}), flush=True)",
                    ]
                ),
                encoding="utf-8",
            )
            import sys as _sys

            runner = AcpRunner(
                AcpBridgeConfig(
                    backend="agy",
                    workdir=td,
                    sessions_file=str(Path(td) / "sessions.json"),
                ),
                command_override=[_sys.executable, str(fake_acp)],
            )
            try:
                turn_res = await runner.ask("room:main", "review please", allow_steer=False)
                self.assertFalse(turn_res.ok)
                self.assertEqual(turn_res.status, "ERROR")
                self.assertEqual(turn_res.stop_reason, "refusal")
            finally:
                await runner.shutdown()

    async def test_issue13_interrupted_discussion_snapshot_resume_reconnect_and_room_isolation(self) -> None:
        self.assertTrue(is_resume_discussion_request("继续刚才的讨论"))
        self.assertTrue(is_resume_discussion_request("@Chatgpt 继续刚才的讨论！"))
        self.assertFalse(is_resume_discussion_request("不要讨论这个了"))

        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(Path(td) / "rooms")
            hub = RoomHub(
                store,
                coalesce_window_ms=0,
                member_reply_probability=0.0,
                max_discussion_rounds=2,
                max_discussion_hard_cap=6,
                discussion_member_timeout_seconds=0.05,
            )
            hub.register("room_a", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="GA")
            hub.register("room_a", member_id="neko", display_name="Gemini", role="member", group_openid="GA")
            hub.register("room_a", member_id="fish", display_name="Deepseek", role="member", group_openid="GA")

            hub.register("room_b", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="GB")
            hub.register("room_b", member_id="neko", display_name="Gemini", role="member", group_openid="GB")

            # 1. Start public discussion round 1 in room_a
            hub.ingest("room_a", member_id="dragon", text="评审架构方案", msg_id="a1", group_openid="GA", sender_openid="U1", sender_name="Kanna")
            dj1 = await hub.poll("room_a", member_id="dragon", timeout=0.2)
            await hub.submit_reply(
                "room_a",
                member_id="dragon",
                job_id=dj1[0]["job_id"],
                text=f"@Gemini @Deepseek 评审 RoomHub 稳定性方案\n{DISCUSS_MARKER}",
            )
            fj1 = await hub.poll("room_a", member_id="fish", timeout=0.2)
            # fish answers, neko has NOT polled yet (still queued!)
            await hub.submit_reply("room_a", member_id="fish", job_id=fj1[0]["job_id"], text="建议先做迟到拒收")

            # 2. Explicit /stop interrupts discussion -> cancels immediately + saves snapshot in room_a only
            hub.control("room_a", action="stop")
            self.assertTrue(hub.status("room_a")["has_discussion_snapshot"])
            self.assertFalse(hub.status("room_b")["has_discussion_snapshot"])
            # Unpolled old discuss job for neko MUST be dropped!
            self.assertEqual(await hub.poll("room_a", member_id="neko", timeout=0.05), [])
            # Unrelated dinner turn afterwards does NOT erase the saved discussion snapshot
            hub.ingest("room_a", member_id="dragon", text="晚饭吃啥", msg_id="a2", group_openid="GA", sender_openid="U1", sender_name="Kanna")
            dj_dinner = await hub.poll("room_a", member_id="dragon", timeout=0.2)
            await hub.submit_reply("room_a", member_id="dragon", job_id=dj_dinner[0]["job_id"], text="吃面吧")

            # 3. Cross-room isolation: saying "继续刚才的讨论" in room_b must NOT get room_a's snapshot
            res_b = hub.ingest("room_b", member_id="dragon", text="继续刚才的讨论", msg_id="b1", group_openid="GB", sender_openid="U1", sender_name="Kanna")
            self.assertFalse(res_b["resumed_discussion"])
            db1 = await hub.poll("room_b", member_id="dragon", timeout=0.2)
            self.assertNotIn("[待续接的公开讨论快照]", db1[0]["prompt"])

            # 4. Saying "继续刚才的讨论" in room_a routes to Lead with snapshot (round 1/2, fish's statement, neko pending)
            res_a = hub.ingest("room_a", member_id="dragon", text="继续刚才的讨论", msg_id="a3", group_openid="GA", sender_openid="U1", sender_name="Kanna")
            self.assertTrue(res_a["resumed_discussion"])
            dj_resume = await hub.poll("room_a", member_id="dragon", timeout=0.2)
            self.assertEqual(len(dj_resume), 1)
            self.assertIn("[待续接的公开讨论快照]", dj_resume[0]["prompt"])
            self.assertIn("第 1/2 轮", dj_resume[0]["prompt"])
            self.assertIn("建议先做迟到拒收", dj_resume[0]["prompt"])
            self.assertIn("Gemini", dj_resume[0]["prompt"])
            # Non-lead did NOT get prematurely dispatched before moderator starts next round
            self.assertEqual(await hub.poll("room_a", member_id="neko", timeout=0.05), [])

            # Moderator kicks off Round 2/2 (new job_id, respects existing round limit)
            await hub.submit_reply(
                "room_a",
                member_id="dragon",
                job_id=dj_resume[0]["job_id"],
                text=f"@Gemini @Deepseek 接着补完你的意见\n{DISCUSS_MARKER}",
            )
            nj2 = await hub.poll("room_a", member_id="neko", timeout=0.2)
            fj2 = await hub.poll("room_a", member_id="fish", timeout=0.2)
            self.assertEqual(nj2[0]["delegation_round"], 2)
            self.assertEqual(fj2[0]["delegation_round"], 2)

            # 5. Reconnect after timeout drops stale queued job and never delivers old round alongside new round
            await hub.submit_reply("room_a", member_id="fish", job_id=fj2[0]["job_id"], text="第二轮没问题")
            # neko times out (50ms) and reconnects
            await asyncio.sleep(0.08)
            hub.register("room_a", member_id="neko", display_name="Gemini", role="member", group_openid="GA")
            self.assertEqual(await hub.poll("room_a", member_id="neko", timeout=0.05), [])
            # Moderator gets round-2 report and hits budget 2/2 -> /continue still works!
            rep2 = await hub.poll("room_a", member_id="dragon", timeout=0.2)
            r_pause = await hub.submit_reply(
                "room_a",
                member_id="dragon",
                job_id=rep2[0]["job_id"],
                text=f"@Gemini 再确认一下\n{DISCUSS_MARKER}",
            )
            self.assertIn("/continue", r_pause["send_text"])
            c_res = hub.control("room_a", action="continue")
            self.assertTrue(c_res["ok"])
            self.assertEqual(c_res["round"], 3)
            nj3 = await hub.poll("room_a", member_id="neko", timeout=0.2)
            self.assertEqual(len(nj3), 1)
            self.assertEqual(nj3[0]["delegation_round"], 3)
            hub.shutdown()


if __name__ == "__main__":
    unittest.main()
