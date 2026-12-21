from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any

from mochipaw.bridge.acp_process import AcpTurnResult
from mochipaw.bridge.service import AcpQQBridgeService
from mochipaw.config import AcpBridgeConfig, AppConfig, ArknightsConfig, QQOfficialConfig, RoomConfig, RuntimeConfig
from mochipaw.room.client import RoomClient
from mochipaw.room.hub import RoomHTTPServer, RoomHub
from mochipaw.room.store import RoomStore
from mochipaw.room.valves import DISCUSS_MARKER


class _FakeChannel:
    def __init__(self) -> None:
        self.sent_markdown: list[dict[str, Any]] = []
        self.sent_text: list[dict[str, Any]] = []
        self.last_sent_msg_meta: dict[str, str] = {}

    def start_background(self) -> None:
        return None

    async def close(self) -> None:
        return None

    def can_stream_c2c(self, *_args: Any, **_kwargs: Any) -> bool:
        return False

    async def send_c2c_markdown(
        self,
        user_openid: str,
        text: str,
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
        **_kwargs: Any,
    ) -> str:
        self.sent_markdown.append(
            {"user_openid": user_openid, "text": text, "reply_msg_id": reply_msg_id, "group_openid": group_openid}
        )
        return "native"

    async def send_c2c_text(
        self,
        user_openid: str,
        text: str,
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
        **_kwargs: Any,
    ) -> list[dict[str, Any]]:
        self.sent_text.append(
            {"user_openid": user_openid, "text": text, "reply_msg_id": reply_msg_id, "group_openid": group_openid}
        )
        return [{}]


class _FakeSteeringAcp:
    """Fake AcpRunner supporting deterministic mid-turn steering (AGY/Codex) OR deferred merge (DSH)."""

    def __init__(self, *, supports_steering: bool) -> None:
        self._supports_steering = supports_steering
        self.backend = "codex" if supports_steering else "dsh"
        self.prompts: list[tuple[str, bool]] = []
        self.inventory_tool_calls: int = 0
        self.aborted_sessions: list[str] = []
        self.first_turn_started = asyncio.Event()
        self.allow_first_turn_finish = asyncio.Event()
        self.steered_received = asyncio.Event()
        self._active_first_future: asyncio.Future[AcpTurnResult] | None = None
        self.requires_plugin_sync = False

    def supports_steering_for(self, _session_key: str) -> bool:
        return self._supports_steering

    def set_rules_text(self, _txt: str) -> None:
        return None

    def set_mcp_endpoint(self, _url: str, _token: str) -> None:
        return None

    def known_session_keys(self) -> list[str]:
        return []

    def get_conversation_id(self, _session_key: str) -> str:
        return ""

    def get_context_usage(self, _session_key: str) -> None:
        return None

    async def abort(self, session_key: str, force_kill: bool = False) -> bool:
        self.aborted_sessions.append(session_key)
        if self._active_first_future is not None and not self._active_first_future.done():
            self._active_first_future.set_result(
                AcpTurnResult(conversation_id="c1", status="CANCELLED", response="", cancelled=True)
            )
        self.allow_first_turn_finish.set()
        return True

    async def shutdown(self) -> None:
        return None

    async def ask(self, session_key: str, prompt: str, *, allow_steer: bool = True, **_kwargs: Any) -> AcpTurnResult:
        self.prompts.append((prompt, allow_steer))
        # First call performs the expensive inventory lookup ONCE
        if len(self.prompts) == 1:
            self.inventory_tool_calls += 1
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[AcpTurnResult] = loop.create_future()
            self._active_first_future = fut
            self.first_turn_started.set()
            if self._supports_steering:
                return await fut
            await self.allow_first_turn_finish.wait()
            if fut.done():
                return fut.result()
            return AcpTurnResult(
                conversation_id="c1",
                status="SUCCESS",
                response="初版结果：库存已查完（未含补充条件）。",
            )

        # Live steer supersedes the first call and reuses already-fetched inventory without re-querying
        if self._supports_steering and allow_steer:
            if self._active_first_future is not None and not self._active_first_future.done():
                self._active_first_future.set_result(
                    AcpTurnResult(conversation_id="c1", status="SUPERSEDED", response="", superseded=True)
                )
            self.steered_received.set()
            return AcpTurnResult(
                conversation_id="c1",
                status="SUCCESS",
                response=f"实时合并结果（复用库存，tool_calls={self.inventory_tool_calls}）：已含望专三并排除活动商店。",
            )

        # Deferred merge pass for non-steering engine (DSH): reuses session context without re-querying tool
        return AcpTurnResult(
            conversation_id="c1",
            status="SUCCESS",
            response=f"暂存合并结果（复用库存，tool_calls={self.inventory_tool_calls}）：已含望专三并排除活动商店。",
        )


def _make_bridge_config(root: Path, *, member_id: str, display_name: str, hub_url: str, token: str) -> AppConfig:
    return AppConfig(
        qq_official=QQOfficialConfig(
            app_id="1001",
            client_secret="sec",
            allowed_openids=["U1"],
            group_enabled=True,
            allowed_group_openids=["G1"],
            group_allow_active_fallback=True,
            inbound_media_dir=str(root / "in"),
            outbound_media_dir=str(root / "out"),
        ),
        acp_bridge=AcpBridgeConfig(
            backend="agy",
            workdir=str(root),
            prewarm_on_startup=False,
            mcp_enabled=False,
            sessions_file=str(root / "sessions.json"),
        ),
        arknights=ArknightsConfig(enabled=False, mock_mode=True),
        runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
        room=RoomConfig(
            enabled=True,
            hub_url=hub_url,
            token=token,
            member_id=member_id,
            display_name=display_name,
            role="lead",
            default_room_id="main",
            group_bindings={"G1": "main"},
            allow_active_fallback=True,
        ),
    )


class Issue15ContinuousSupplementTests(unittest.IsolatedAsyncioTestCase):
    async def test_unstarted_and_queued_messages_merge_in_order_preserving_sender_quote_and_attachments(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hub = RoomHub(RoomStore(td), coalesce_window_ms=40, member_reply_probability=0.0)
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G1")
            hub.register("main", member_id="neko", display_name="Gemini", role="member", group_openid="G1")

            # Seed an earlier message so the follow-up can reliably quote it
            hub.ingest("main", member_id="dragon", text="上次库存快照", msg_id="m_prev", msg_idx="idx_prev", group_openid="G1", sender_name="Kanna")
            await asyncio.sleep(0.06)
            j_prev = (await hub.poll("main", member_id="dragon", timeout=0.1))[0]
            await hub.submit_reply("main", member_id="dragon", job_id=j_prev["job_id"], text="记住了")

            # 3 consecutive messages arrive BEFORE the coalesce window locks!
            r1 = hub.ingest(
                "main",
                member_id="dragon",
                text="查一下方舟材料缺口",
                msg_id="m1",
                group_openid="G1",
                sender_name="Kanna",
                attachment_notes=["[用户附带普通文件: D:\\d\\depot1.json]"],
            )
            r2 = hub.ingest(
                "main",
                member_id="dragon",
                text="顺便算望的专三",
                msg_id="m2",
                ref_msg_idx="idx_prev",
                group_openid="G1",
                sender_name="Kanna",
            )
            r3 = hub.ingest(
                "main",
                member_id="dragon",
                text="别算活动商店的材料",
                msg_id="m3",
                group_openid="G1",
                sender_name="Bob",
                attachment_notes=["[用户附带普通文件: D:\\d\\shop_exclude.txt]"],
            )
            self.assertFalse(r1.get("supplemented", False))
            self.assertTrue(r2["supplemented"])
            self.assertTrue(r3["supplemented"])
            self.assertEqual(r2["turn_id"], r1["turn_id"])
            self.assertEqual(r3["turn_id"], r1["turn_id"])

            await asyncio.sleep(0.07)
            # Even after locking (job still sitting unpolled in pending_jobs), a 4th supplement merges cleanly too!
            r4 = hub.ingest(
                "main",
                member_id="dragon",
                text="再按优先级排个序",
                msg_id="m4",
                group_openid="G1",
                sender_name="Kanna",
            )
            self.assertTrue(r4["supplemented"])

            jobs = await hub.poll("main", member_id="dragon", timeout=0.1)
            self.assertEqual(len(jobs), 1)
            prompt = jobs[0]["prompt"]
            idx1 = prompt.find("查一下方舟材料缺口")
            idx2 = prompt.find("顺便算望的专三")
            idx3 = prompt.find("别算活动商店的材料")
            idx4 = prompt.find("再按优先级排个序")
            self.assertTrue(0 <= idx1 < idx2 < idx3 < idx4)
            self.assertIn('[引用 Kanna: "上次库存快照"]', prompt)
            self.assertIn("D:\\d\\depot1.json", prompt)
            self.assertIn("Bob] 别算活动商店的材料", prompt)
            self.assertIn("D:\\d\\shop_exclude.txt", prompt)
            hub.shutdown()

    async def test_live_steering_engine_and_non_steering_deferred_merge_end_to_end(self) -> None:
        # 1. Steering-capable engine (AGY/Codex): live steer merges without duplicate tool calls or duplicate sends
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hub = RoomHub(RoomStore(root / "rooms"), coalesce_window_ms=0, member_reply_probability=0.0)
            srv = RoomHTTPServer(hub, auth_token="tok15", host="127.0.0.1", port=0)
            await srv.start()
            try:
                cfg = _make_bridge_config(
                    root,
                    member_id="dragon",
                    display_name="Chatgpt",
                    hub_url=f"http://127.0.0.1:{srv.bound_port}",
                    token="tok15",
                )
                chan = _FakeChannel()
                svc = AcpQQBridgeService(cfg, channel=chan, room_client=RoomClient(cfg.room.hub_url, token="tok15"))
                fake_acp = _FakeSteeringAcp(supports_steering=True)
                svc.acp = fake_acp  # type: ignore[assignment]
                await svc.start()
                try:
                    for _ in range(40):
                        if hub.status("main")["members"]:
                            break
                        await asyncio.sleep(0.02)

                    hub.ingest("main", member_id="dragon", text="查一下方舟材料缺口", msg_id="s1", group_openid="G1", sender_name="Kanna")
                    await asyncio.wait_for(fake_acp.first_turn_started.wait(), timeout=2.0)

                    # Two supplements arrive while executing -> live steer triggered!
                    hub.ingest("main", member_id="dragon", text="顺便算望的专三", msg_id="s2", group_openid="G1", sender_name="Kanna")
                    await asyncio.wait_for(fake_acp.steered_received.wait(), timeout=2.0)

                    for _ in range(60):
                        if chan.sent_markdown:
                            break
                        await asyncio.sleep(0.03)

                    # Only ONE final merged reply sent to QQ & RoomStore; inventory tool called ONLY ONCE
                    self.assertEqual(len(chan.sent_markdown), 1)
                    self.assertIn("实时合并结果（复用库存，tool_calls=1）", chan.sent_markdown[0]["text"])
                    self.assertEqual(fake_acp.inventory_tool_calls, 1)
                    replies = [ev for ev in hub.store.tail("main", limit=20) if ev.kind == "reply"]
                    self.assertEqual(len(replies), 1)
                finally:
                    await svc.stop()
            finally:
                await srv.stop()

        # 2. Non-steering engine (DSH): defers supplements during execution and merges BEFORE final reply
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hub = RoomHub(RoomStore(root / "rooms"), coalesce_window_ms=0, member_reply_probability=0.0)
            srv = RoomHTTPServer(hub, auth_token="tok15", host="127.0.0.1", port=0)
            await srv.start()
            try:
                cfg = _make_bridge_config(
                    root,
                    member_id="fish",
                    display_name="Deepseek",
                    hub_url=f"http://127.0.0.1:{srv.bound_port}",
                    token="tok15",
                )
                chan = _FakeChannel()
                svc = AcpQQBridgeService(cfg, channel=chan, room_client=RoomClient(cfg.room.hub_url, token="tok15"))
                fake_acp = _FakeSteeringAcp(supports_steering=False)
                svc.acp = fake_acp  # type: ignore[assignment]
                await svc.start()
                try:
                    for _ in range(40):
                        if hub.status("main")["members"]:
                            break
                        await asyncio.sleep(0.02)

                    hub.ingest("main", member_id="fish", text="查一下方舟材料缺口", msg_id="d1", group_openid="G1", sender_name="Kanna")
                    await asyncio.wait_for(fake_acp.first_turn_started.wait(), timeout=2.0)

                    # Two follow-ups arrive while DSH is busy executing step 1
                    hub.ingest("main", member_id="fish", text="顺便算望的专三", msg_id="d2", group_openid="G1", sender_name="Kanna")
                    hub.ingest("main", member_id="fish", text="别算活动商店的材料", msg_id="d3", group_openid="G1", sender_name="Kanna")
                    await asyncio.sleep(0.08)  # allow poll loop to deliver both supplements to bridge

                    # Release step 1 -> bridge MUST NOT send old partial answer; it merges both supplements first!
                    fake_acp.allow_first_turn_finish.set()
                    for _ in range(60):
                        if chan.sent_markdown:
                            break
                        await asyncio.sleep(0.03)

                    self.assertEqual(len(chan.sent_markdown), 1)
                    self.assertIn("暂存合并结果（复用库存，tool_calls=1）", chan.sent_markdown[0]["text"])
                    self.assertEqual(fake_acp.inventory_tool_calls, 1)
                    # Verify both follow-ups were merged in chronological order in the merge prompt
                    merge_prompt = fake_acp.prompts[-1][0]
                    self.assertIn("顺便算望的专三", merge_prompt)
                    self.assertIn("别算活动商店的材料", merge_prompt)
                    self.assertLess(merge_prompt.find("顺便算望的专三"), merge_prompt.find("别算活动商店的材料"))
                    # RoomStore recorded ONLY the single final merged reply (no duplicate old + revised spam!)
                    replies = [ev for ev in hub.store.tail("main", limit=20) if ev.kind == "reply"]
                    self.assertEqual(len(replies), 1)
                finally:
                    await svc.stop()
            finally:
                await srv.stop()

    async def test_public_discussion_supplement_independent_parallel_task_and_explicit_stop_abort(self) -> None:
        # 1. Public discussion receives user supplement -> preserves valid statements & round progress, feeds moderator + members
        with tempfile.TemporaryDirectory() as td:
            hub = RoomHub(RoomStore(td), coalesce_window_ms=0, member_reply_probability=0.0)
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G1")
            hub.register("main", member_id="neko", display_name="Gemini", role="member", group_openid="G1")
            hub.register("main", member_id="fish", display_name="Deepseek", role="member", group_openid="G1")

            hub.ingest("main", member_id="dragon", text="讨论下方案", msg_id="m1", group_openid="G1", sender_name="Kanna")
            dj = (await hub.poll("main", member_id="dragon", timeout=0.1))[0]
            await hub.submit_reply("main", member_id="dragon", job_id=dj["job_id"], text=f"@Gemini @Deepseek 评估方案\n{DISCUSS_MARKER}")

            nj = (await hub.poll("main", member_id="neko", timeout=0.1))[0]
            fj = (await hub.poll("main", member_id="fish", timeout=0.1))[0]
            r_fish = await hub.submit_reply("main", member_id="fish", job_id=fj["job_id"], text="鱼的一轮有效意见")
            self.assertTrue(r_fish["accepted"])

            # User supplements mid-discussion while neko is still working
            supp = hub.ingest("main", member_id="dragon", text="补充一下：别算活动商店的材料", msg_id="m2", group_openid="G1", sender_name="Kanna")
            self.assertTrue(supp["supplemented"])
            # neko receives a live supplement event for its active discuss job
            n_supps = await hub.poll("main", member_id="neko", timeout=0.1)
            self.assertEqual(len(n_supps), 1)
            self.assertEqual(n_supps[0]["kind"], "supplement")
            self.assertIn("别算活动商店的材料", n_supps[0]["prompt"])

            # neko finishes round 1 -> moderator's discuss_report includes BOTH fish's preserved statement AND the supplement!
            r_neko = await hub.submit_reply(
                "main",
                member_id="neko",
                job_id=nj["job_id"],
                text="猫已按补充意见完成评估",
                seen_supplement_seq=int(n_supps[0]["meta"]["supplement_seq"]),
            )
            self.assertTrue(r_neko["accepted"])
            rep = await hub.poll("main", member_id="dragon", timeout=0.1)
            self.assertEqual(len(rep), 1)
            self.assertEqual(rep[0]["kind"], "discuss_report")
            self.assertIn("[讨论期间用户补充要求", rep[0]["prompt"])
            self.assertIn("别算活动商店的材料", rep[0]["prompt"])
            self.assertEqual(hub.status("main")["discussion_round"], 1)
            hub.shutdown()

        # 2. Independent @idle_member task runs in parallel without cancelling or overwriting active task
        with tempfile.TemporaryDirectory() as td:
            hub = RoomHub(RoomStore(td), coalesce_window_ms=0, member_reply_probability=0.0)
            hub.register("main", member_id="dragon", display_name="Chatgpt", role="lead", group_openid="G1")
            hub.register("main", member_id="neko", display_name="Gemini", role="member", group_openid="G1")
            hub.register("main", member_id="fish", display_name="Deepseek", role="member", group_openid="G1")

            hub.ingest("main", member_id="neko", text="@Gemini 查方舟材料", raw_text="@Gemini 查方舟材料", msg_id="p1", group_openid="G1", sender_name="Kanna", is_mention_me=True)
            nj = (await hub.poll("main", member_id="neko", timeout=0.1))[0]

            # While Gemini is busy, user explicitly @Deepseek for an unrelated independent task
            ind = hub.ingest("main", member_id="fish", text="@Deepseek 讲个冷笑话", raw_text="@Deepseek 讲个冷笑话", msg_id="p2", group_openid="G1", sender_name="Kanna", is_mention_me=True)
            self.assertTrue(ind.get("independent"))
            self.assertNotEqual(ind["turn_id"], nj["turn_id"])

            fj = (await hub.poll("main", member_id="fish", timeout=0.1))[0]
            self.assertIn("讲个冷笑话", fj["prompt"])

            # Both independent Deepseek and original Gemini succeed without clobbering each other!
            rf = await hub.submit_reply("main", member_id="fish", job_id=fj["job_id"], text="冷笑话：鱼忘记了自己是鱼")
            rn = await hub.submit_reply("main", member_id="neko", job_id=nj["job_id"], text="方舟材料查好了")
            self.assertTrue(rf["accepted"] and rf["should_send"])
            self.assertTrue(rn["accepted"] and rn["should_send"])

            # Race-window guard: submitting with stale seen_supplement_seq asks bridge to merge before sending
            hub.ingest("main", member_id="dragon", text="查库存", msg_id="r1", group_openid="G1", sender_name="Kanna")
            j_race = (await hub.poll("main", member_id="dragon", timeout=0.1))[0]
            hub.ingest("main", member_id="dragon", text="顺便排除活动商店", msg_id="r2", group_openid="G1", sender_name="Kanna")
            race_res = await hub.submit_reply(
                "main",
                member_id="dragon",
                job_id=j_race["job_id"],
                text="旧版本结果",
                seen_supplement_seq=0,
            )
            self.assertFalse(race_res["accepted"])
            self.assertFalse(race_res["should_send"])
            self.assertTrue(race_res.get("needs_followup_merge"))
            self.assertTrue(any("顺便排除活动商店" in x for x in (race_res.get("pending_supplements") or [])))
            final_res = await hub.submit_reply(
                "main",
                member_id="dragon",
                job_id=j_race["job_id"],
                text="合并最终结果",
                seen_supplement_seq=int(race_res["latest_supplement_seq"]),
            )
            self.assertTrue(final_res["accepted"] and final_res["should_send"])
            hub.shutdown()

        # 3. Explicit /stop aborts active bridge ACP job immediately and prevents old reply from sending
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hub = RoomHub(RoomStore(root / "rooms"), coalesce_window_ms=0, member_reply_probability=0.0)
            srv = RoomHTTPServer(hub, auth_token="tok15", host="127.0.0.1", port=0)
            await srv.start()
            try:
                cfg = _make_bridge_config(
                    root,
                    member_id="dragon",
                    display_name="Chatgpt",
                    hub_url=f"http://127.0.0.1:{srv.bound_port}",
                    token="tok15",
                )
                chan = _FakeChannel()
                svc = AcpQQBridgeService(cfg, channel=chan, room_client=RoomClient(cfg.room.hub_url, token="tok15"))
                fake_acp = _FakeSteeringAcp(supports_steering=False)
                svc.acp = fake_acp  # type: ignore[assignment]
                await svc.start()
                try:
                    for _ in range(40):
                        if hub.status("main")["members"]:
                            break
                        await asyncio.sleep(0.02)

                    hub.ingest("main", member_id="dragon", text="跑一个很慢的任务", msg_id="x1", group_openid="G1", sender_name="Kanna")
                    await asyncio.wait_for(fake_acp.first_turn_started.wait(), timeout=2.0)

                    # Explicit /stop cancels turn and pushes abort to the active bridge
                    hub.control("main", action="stop")
                    for _ in range(40):
                        if fake_acp.aborted_sessions:
                            break
                        await asyncio.sleep(0.03)
                    await asyncio.sleep(0.1)

                    self.assertIn("room:main", fake_acp.aborted_sessions)
                    self.assertEqual(chan.sent_markdown, [])
                    replies = [ev for ev in hub.store.tail("main", limit=20) if ev.kind == "reply"]
                    self.assertEqual(replies, [])
                finally:
                    await svc.stop()
            finally:
                await srv.stop()


if __name__ == "__main__":
    unittest.main()
