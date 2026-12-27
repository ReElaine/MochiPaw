from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from mochipaw.bot.qq_official import (
    INTENT_GROUP_AND_C2C_EVENT,
    OfficialQQMessage,
)
from mochipaw.bridge.acp_runner import (
    AcpRunner,
    select_dsh_account_fallback_model,
)
from mochipaw.bridge.service import AcpQQBridgeService, AgyQQBridgeService
from mochipaw.config import AcpBridgeConfig, AgyBridgeConfig, AppConfig, ArknightsConfig, QQOfficialConfig, RuntimeConfig
from mochipaw.core.task_manager import TaskRecord
from mochipaw.core.types import SessionContext
from tests.qq_bridge_fixtures import MOCK_ACP_BASIC_SCRIPT, _MockQQPlatform


class AcpQQBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_qq_official_ws_bridge_end_to_end_and_reverse_wakeup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mock_script = root / "mock_acp_basic.py"
            mock_script.write_text(MOCK_ACP_BASIC_SCRIPT, encoding="utf-8")

            platform = _MockQQPlatform(fail_passive_once=True)
            await platform.start()
            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(
                        enabled=True,
                        mock_mode=True,
                        copilot_cache_dir=str(root / "data" / "copilots"),
                    ),
                    runtime=RuntimeConfig(
                        data_dir=str(root / "data"),
                        screenshot_dir=str(root / "data" / "screenshots"),
                    ),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=["OPENID_USER_1"],
                        inbound_media_dir=str(root / "data" / "qq_inbound"),
                        markdown_mode="text",
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="acp",
                        workdir=str(root),
                        idle_timeout_seconds=60,
                        prewarm_on_startup=False,
                        progress_hint_seconds=0,
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        mcp_path="/mcp",
                        reverse_wakeup_enabled=True,
                        max_auto_callbacks=1,
                        sessions_file=str(root / "data" / "agy_sessions.json"),
                    ),
                )

                # Start service, then point mock agy script at the live bound MCP HTTP port
                service = AgyQQBridgeService(cfg, agy_command_override=[sys.executable, str(mock_script)])
                await service.start()
                mcp_url = f"http://127.0.0.1:{service.mcp_server.bound_port}/mcp"
                service.agy._command_override = [sys.executable, str(mock_script), "--mock-mcp-url", mcp_url]

                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                    self.assertEqual(len(platform.identified_payloads), 1)
                    self.assertEqual(platform.identified_payloads[0]["intents"], INTENT_GROUP_AND_C2C_EVENT)
                    self.assertEqual(platform.identified_payloads[0]["token"], "QQBot tok_mock_123")

                    # 1. Quick command /status (first passive fails -> auto-retries as active without msg_id!)
                    await platform.push_c2c_event("msg_status_1", "OPENID_USER_1", "/status", seq=2)
                    # Duplicate msg_id should be ignored
                    await platform.push_c2c_event("msg_status_1", "OPENID_USER_1", "/status", seq=3)

                    for _ in range(40):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertEqual(len(platform.sent_messages), 1)
                    self.assertIn("AGY", platform.sent_messages[0]["payload"]["content"])
                    self.assertNotIn("msg_id", platform.sent_messages[0]["payload"])  # Fell back to active!
                    self.assertFalse(service.agy.is_process_warm("OPENID_USER_1"))  # Quick cmd didn't wake AGY!

                    # 2. User asks to capture screenshot -> wakes AGY -> calls HTTP MCP screen_capture(send_to_qq=True)
                    await platform.push_c2c_event("msg_cap_2", "OPENID_USER_1", "帮我截屏看看", seq=4)
                    for _ in range(60):
                        if len(platform.sent_messages) >= 3 and len(platform.uploaded_files) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertGreaterEqual(len(platform.uploaded_files), 1)
                    self.assertEqual(platform.uploaded_files[0]["payload"]["file_type"], 1)
                    self.assertEqual(platform.sent_messages[-1]["payload"]["msg_type"], 7)
                    self.assertEqual(service.agy.get_conversation_id("OPENID_USER_1"), "conv-new-001")

                    # 3. Background task completes while AGY is idle -> Reverse-Wakeup AGY + auto-send settlement shot!
                    shot_path = root / "data" / "screenshots" / "settlement_test.png"
                    shot_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)

                    async def _fake_copilot(rec: TaskRecord, _ev: asyncio.Event) -> str:
                        await asyncio.sleep(0.05)
                        rec.metadata["settlement_screenshot_path"] = str(shot_path)
                        rec.metadata["qq_openid"] = "OPENID_USER_1"
                        return "✅ 抄作业 OS-EX-8 已完成"

                    before_msgs = len(platform.sent_messages)
                    service.task_manager.start_background_task(
                        name="抄作业 OS-EX-8",
                        runner=_fake_copilot,
                        ctx=SessionContext(session_id="mcp:agy-qq"),
                    )

                    for _ in range(80):
                        if len(platform.sent_messages) >= before_msgs + 2:
                            break
                        await asyncio.sleep(0.05)
                    callback_text_msg = platform.sent_messages[before_msgs]["payload"]["content"]
                    self.assertIn("已收到后台回调并验图（has_shot=True, conv=conv-new-001）", callback_text_msg)
                    # Auto-attached settlement image
                    self.assertEqual(platform.sent_messages[before_msgs + 1]["payload"]["msg_type"], 7)

                    # 4. Circuit breaker: max_auto_callbacks=1 already used -> next task falls back to direct push
                    before_msgs2 = len(platform.sent_messages)

                    async def _fake_copilot_2(rec: TaskRecord, _ev: asyncio.Event) -> str:
                        await asyncio.sleep(0.05)
                        rec.metadata["qq_openid"] = "OPENID_USER_1"
                        return "第二次完成"

                    service.task_manager.start_background_task(
                        name="抄作业 OS-EX-9",
                        runner=_fake_copilot_2,
                        ctx=SessionContext(session_id="mcp:agy-qq"),
                    )
                    for _ in range(60):
                        if len(platform.sent_messages) >= before_msgs2 + 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("熔断保护", platform.sent_messages[before_msgs2]["payload"]["content"])

                    # 5. Re-entrancy guard: if task_wait is actively awaiting, do NOT fire reverse-wakeup or direct push!
                    service._auto_callback_counts["OPENID_USER_1"] = 0
                    before_msgs3 = len(platform.sent_messages)

                    async def _awaited_task(rec: TaskRecord, _ev: asyncio.Event) -> str:
                        await asyncio.sleep(0.12)
                        rec.metadata["qq_openid"] = "OPENID_USER_1"
                        return "被 task_wait 守候完成"

                    rec3 = service.task_manager.start_background_task(
                        name="守候任务",
                        runner=_awaited_task,
                        ctx=SessionContext(session_id="mcp:agy-qq"),
                    )
                    waited_rec, finished = await service.task_manager.wait_for_task(rec3.task_id, timeout_seconds=5.0)
                    self.assertTrue(finished)
                    self.assertEqual(waited_rec.task_id, rec3.task_id)
                    await asyncio.sleep(0.2)
                    self.assertEqual(len(platform.sent_messages), before_msgs3)  # Zero duplicate wakeup!

                    # 6. /model, /model 2, /effort, /usage commands work cleanly in ACP mode!
                    m0 = len(platform.sent_messages)
                    await platform.push_c2c_event("msg_model_list", "OPENID_USER_1", "/model", seq=10)
                    for _ in range(40):
                        if len(platform.sent_messages) >= m0 + 1:
                            break
                        await asyncio.sleep(0.05)
                    list_txt = platform.sent_messages[m0]["payload"]["content"]
                    self.assertIn("gemini-4-neon-high", list_txt)
                    self.assertIn("claude-sonnet-5-5-high", list_txt)

                    await platform.push_c2c_event("msg_model_set", "OPENID_USER_1", "/model 2", seq=11)
                    for _ in range(40):
                        if len(platform.sent_messages) >= m0 + 2:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("claude-sonnet-5-5-high", platform.sent_messages[m0 + 1]["payload"]["content"])

                    await platform.push_c2c_event("msg_effort_set", "OPENID_USER_1", "/effort high", seq=12)
                    for _ in range(40):
                        if len(platform.sent_messages) >= m0 + 3:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("high", platform.sent_messages[m0 + 2]["payload"]["content"])

                    await platform.push_c2c_event("msg_usage_q", "OPENID_USER_1", "/usage", seq=13)
                    for _ in range(40):
                        if len(platform.sent_messages) >= m0 + 4:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("63%", platform.sent_messages[m0 + 3]["payload"]["content"])

                    await platform.push_c2c_event("msg_after_switch", "OPENID_USER_1", "测试新模型", seq=14)
                    for _ in range(60):
                        if len(platform.sent_messages) >= m0 + 5:
                            break
                        await asyncio.sleep(0.05)
                    switched_reply = platform.sent_messages[m0 + 4]["payload"]["content"]
                    self.assertIn("model=claude-sonnet-5-5-high", switched_reply)
                    self.assertIn("effort=high", switched_reply)
                    self.assertIn("conv=conv-new-001", switched_reply)
                finally:
                    await service.stop()
            finally:
                await platform.stop()

    async def test_always_warm_prewarm_on_startup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mock_script = root / "mock_acp_basic.py"
            mock_script.write_text(MOCK_ACP_BASIC_SCRIPT, encoding="utf-8")

            platform = _MockQQPlatform()
            await platform.start()
            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=["OPENID_WARM_1"],
                        inbound_media_dir=str(root / "inbound"),
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="acp",
                        workdir=str(root),
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=True,
                        progress_hint_seconds=0,
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        mcp_path="/mcp",
                        sessions_file=str(root / "data" / "agy_sessions.json"),
                    ),
                )
                service = AgyQQBridgeService(cfg, agy_command_override=[sys.executable, str(mock_script)])
                await service.start()
                try:
                    for _ in range(40):
                        if service.agy.is_process_warm("OPENID_WARM_1"):
                            break
                        await asyncio.sleep(0.05)
                    self.assertTrue(service.agy.is_process_warm("OPENID_WARM_1"))

                    r = await service.agy.ask("OPENID_WARM_1", "热启动测试")
                    self.assertTrue(r.ok)
                    self.assertIn("热启动测试", r.response)
                    await asyncio.sleep(0.15)
                    self.assertTrue(service.agy.is_process_warm("OPENID_WARM_1"))
                finally:
                    await service.stop()
            finally:
                await platform.stop()

    async def test_acp_live_midturn_steering_hot_model_and_cancel(self) -> None:
        mock_acp_script = r'''
import json, os, sys, threading, time
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

args = sys.argv[1:]
if "acp" not in args:
    if "models" in args:
        print("gemini-4-neon-high\tGemini 4 Neon (High)", flush=True)
        print("gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)", flush=True)
        sys.exit(0)
    sys.exit(0)

write_lock = threading.Lock()
state_lock = threading.Lock()
pid = os.getpid()
session_id = "acp-sess-001"
current_model = "gemini-4-neon-high"
current_effort = "high"
current_mode = "default"
active_prompt_id = None
active_cancel = None
perm_events = {}
perm_results = {}

def emit(obj):
    with write_lock:
        print(json.dumps(obj, ensure_ascii=False), flush=True)

def run_turn(rid, text, cancel_ev):
    global active_prompt_id
    if "SLOW_TOOL" in text:
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": session_id, "update": {"sessionUpdate": "tool_call", "title": "MCP Tool emulator_status", "status": "in_progress"}},
        })
        ev = threading.Event()
        perm_events["perm-1"] = ev
        emit({
            "jsonrpc": "2.0",
            "id": "perm-1",
            "method": "session/request_permission",
            "params": {
                "sessionId": session_id,
                "toolCall": {"title": "MCP Tool emulator_status"},
                "options": [
                    {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
                ],
            },
        })
        ev.wait(timeout=3.0)
        for _ in range(60):
            if cancel_ev.is_set():
                return
            time.sleep(0.05)
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": session_id, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "OLD_UNSTEERED"}}},
        })
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        with state_lock:
            if active_prompt_id == rid:
                active_prompt_id = None
        return

    reply = f"**收到引导**：{text} (pid={pid}, model={current_model}, effort={current_effort}, mode={current_mode}, perm={perm_results.get('perm-1')})"
    emit({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": session_id, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}},
    })
    emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    with state_lock:
        if active_prompt_id == rid:
            active_prompt_id = None

for raw in sys.stdin:
    s = raw.strip()
    if not s:
        continue
    obj = json.loads(s)
    if "id" in obj and "method" not in obj:
        pid_key = obj["id"]
        perm_results[pid_key] = ((obj.get("result") or {}).get("outcome") or {}).get("optionId")
        ev = perm_events.get(pid_key)
        if ev:
            ev.set()
        continue

    method = obj.get("method")
    rid = obj.get("id")
    params = obj.get("params") or {}

    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"sessionCapabilities": {"resume": {}}}}})
    elif method in ("session/new", "session/resume"):
        sid = params.get("sessionId") or session_id
        session_id = sid
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": sid,
                "models": {
                    "availableModels": [
                        {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
                        {"modelId": "gemini-4-hydrogen-low", "name": "Gemini 4 Hydrogen (Low)"},
                    ]
                },
            },
        })
    elif method == "session/set_mode":
        current_mode = params.get("modeId") or current_mode
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/set_model":
        current_model = params.get("modelId") or current_model
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/set_config_option":
        if params.get("configId") == "thought_level":
            current_effort = params.get("value") or current_effort
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/cancel":
        with state_lock:
            if active_prompt_id is not None and active_cancel is not None:
                old_id = active_prompt_id
                active_cancel.set()
                active_prompt_id = None
                emit({"jsonrpc": "2.0", "id": old_id, "result": {"stopReason": "cancelled"}})
    elif method == "session/prompt":
        blocks = params.get("prompt") or []
        txt = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        with state_lock:
            if active_prompt_id is not None and active_cancel is not None:
                old_id = active_prompt_id
                active_cancel.set()
                emit({"jsonrpc": "2.0", "id": old_id, "result": {"stopReason": "end_turn"}})
            cancel_ev = threading.Event()
            active_prompt_id = rid
            active_cancel = cancel_ev
        threading.Thread(target=run_turn, args=(rid, txt, cancel_ev), daemon=True).start()
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acp_script = root / "mock_acp.py"
            acp_script.write_text(mock_acp_script, encoding="utf-8")

            platform = _MockQQPlatform()
            await platform.start()
            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=["OPENID_ACP_1"],
                        inbound_media_dir=str(root / "inbound"),
                        markdown_mode="auto",
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="acp",
                        workdir=str(root),
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=True,
                        progress_hint_seconds=0,
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        mcp_path="/mcp",
                        sessions_file=str(root / "data" / "agy_sessions.json"),
                    ),
                )
                service = AgyQQBridgeService(cfg, agy_command_override=[sys.executable, str(acp_script)])
                await service.start()
                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                    for _ in range(60):
                        if service.agy.is_process_warm("OPENID_ACP_1"):
                            break
                        await asyncio.sleep(0.05)
                    self.assertTrue(service.agy.is_process_warm("OPENID_ACP_1"))
                    self.assertEqual(service.agy.get_conversation_id("OPENID_ACP_1"), "acp-sess-001")
                    live_before = service.agy._processes["OPENID_ACP_1"]
                    pid_before = live_before.proc.pid

                    await platform.push_c2c_event("msg_acp_1", "OPENID_ACP_1", "SLOW_TOOL 先查状态再打DS-1", seq=2)
                    await asyncio.sleep(0.25)
                    await platform.push_c2c_event("msg_acp_2", "OPENID_ACP_1", "改打DS-2吧！", seq=3)

                    for _ in range(60):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    await asyncio.sleep(0.2)

                    self.assertEqual(len(platform.sent_messages), 1)
                    payload = platform.sent_messages[0]["payload"]
                    self.assertEqual(payload["msg_type"], 2)
                    md_content = payload["markdown"]["content"]
                    self.assertIn("改打DS-2吧", md_content)
                    self.assertIn("perm=allow", md_content)
                    self.assertIn("mode=auto", md_content)
                    self.assertNotIn("OLD_UNSTEERED", md_content)
                    self.assertNotIn("已完成本次操作", md_content)
                    import re
                    m_pid = re.search(r"pid=(\d+)", md_content)
                    self.assertIsNotNone(m_pid)
                    inner_pid = m_pid.group(1)

                    await platform.push_c2c_event("msg_m", "OPENID_ACP_1", "/model 2", seq=4)
                    await platform.push_c2c_event("msg_e", "OPENID_ACP_1", "/effort low", seq=5)
                    await platform.push_c2c_event("msg_md", "OPENID_ACP_1", "/md text", seq=6)
                    for _ in range(60):
                        if len(platform.sent_messages) >= 4:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIs(service.agy._processes["OPENID_ACP_1"], live_before)
                    self.assertEqual(service.agy._processes["OPENID_ACP_1"].proc.pid, pid_before)

                    await platform.push_c2c_event("msg_after_hot", "OPENID_ACP_1", "确认热切模型", seq=7)
                    for _ in range(60):
                        if len(platform.sent_messages) >= 5:
                            break
                        await asyncio.sleep(0.05)
                    hot_payload = platform.sent_messages[-1]["payload"]
                    self.assertEqual(hot_payload["msg_type"], 0)
                    self.assertNotIn("**", hot_payload["content"])
                    self.assertIn(f"pid={inner_pid}", hot_payload["content"])
                    self.assertIn("model=gemini-4-hydrogen-low", hot_payload["content"])
                    self.assertIn("effort=low", hot_payload["content"])

                    cnt_before_stop = len(platform.sent_messages)
                    await platform.push_c2c_event("msg_slow_2", "OPENID_ACP_1", "SLOW_TOOL 第二轮", seq=8)
                    await asyncio.sleep(0.2)
                    await platform.push_c2c_event("msg_stop_2", "OPENID_ACP_1", "/stop", seq=9)
                    for _ in range(60):
                        if len(platform.sent_messages) >= cnt_before_stop + 1:
                            break
                        await asyncio.sleep(0.05)
                    await asyncio.sleep(0.2)
                    self.assertEqual(len(platform.sent_messages), cnt_before_stop + 1)
                    self.assertIn("已中止", platform.sent_messages[-1]["payload"]["content"])
                    self.assertTrue(service.agy.is_process_warm("OPENID_ACP_1"))
                    self.assertEqual(service.agy._processes["OPENID_ACP_1"].proc.pid, pid_before)
                finally:
                    await service.stop()
            finally:
                await platform.stop()

    async def test_acp_native_c2c_streaming_and_steer_finalize(self) -> None:
        mock_stream_acp = r'''
import json, sys, threading, time
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

write_lock = threading.Lock()
state_lock = threading.Lock()
session_id = "acp-stream-001"
active_rid = None
active_cancel = None

def emit(obj):
    with write_lock:
        print(json.dumps(obj, ensure_ascii=False), flush=True)

def emit_chunk(text):
    emit({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": session_id, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}},
    })

def run_turn(rid, text, cancel_ev):
    global active_rid
    if "MULTI_CHUNK" in text:
        for part in ("## 进度汇报\n", "第一段内容，", "第二段完整收尾喵！"):
            if cancel_ev.is_set():
                return
            emit_chunk(part)
            time.sleep(0.35)
        if not cancel_ev.is_set():
            emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    elif "STEER_ME_MID_STREAM" in text:
        emit_chunk("先开始说第一句，")
        for _ in range(40):
            if cancel_ev.is_set():
                return
            time.sleep(0.05)
        emit_chunk("旧结尾")
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    else:
        emit_chunk(f"**已改道**：{text}")
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    with state_lock:
        if active_rid == rid:
            active_rid = None

for raw in sys.stdin:
    s = raw.strip()
    if not s:
        continue
    obj = json.loads(s)
    method = obj.get("method")
    rid = obj.get("id")
    params = obj.get("params") or {}
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {}}})
    elif method in ("session/new", "session/resume"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": session_id}})
    elif method in ("session/set_mode", "session/set_model", "session/set_config_option"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        blocks = params.get("prompt") or []
        txt = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        with state_lock:
            if active_rid is not None and active_cancel is not None:
                old_id = active_rid
                active_cancel.set()
                emit({"jsonrpc": "2.0", "id": old_id, "result": {"stopReason": "end_turn"}})
            cancel_ev = threading.Event()
            active_rid = rid
            active_cancel = cancel_ev
        threading.Thread(target=run_turn, args=(rid, txt, cancel_ev), daemon=True).start()
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "mock_stream_acp.py"
            script.write_text(mock_stream_acp, encoding="utf-8")

            platform = _MockQQPlatform(allow_stream_messages=True)
            await platform.start()
            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=["OPENID_STRM_1"],
                        inbound_media_dir=str(root / "inbound"),
                        markdown_mode="auto",
                        streaming_enabled=True,
                        stream_throttle_ms=300,
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="acp",
                        workdir=str(root),
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=True,
                        progress_hint_seconds=0,
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        mcp_path="/mcp",
                        sessions_file=str(root / "data" / "agy_sessions.json"),
                    ),
                )
                service = AgyQQBridgeService(cfg, agy_command_override=[sys.executable, str(script)])
                await service.start()
                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                    for _ in range(60):
                        if service.agy.is_process_warm("OPENID_STRM_1"):
                            break
                        await asyncio.sleep(0.05)

                    await platform.push_c2c_event("msg_s1", "OPENID_STRM_1", "MULTI_CHUNK", seq=2)
                    for _ in range(80):
                        if any(f["payload"]["input_state"] == 10 for f in platform.stream_frames):
                            break
                        await asyncio.sleep(0.05)

                    frames_1 = [f["payload"] for f in platform.stream_frames]
                    self.assertGreaterEqual(len(frames_1), 3)
                    self.assertEqual(frames_1[0]["input_mode"], "replace")
                    self.assertEqual(frames_1[0]["content_type"], "markdown")
                    self.assertEqual(frames_1[0]["input_state"], 1)
                    self.assertEqual(frames_1[0]["index"], 0)
                    self.assertNotIn("stream_msg_id", frames_1[0])

                    seq0 = frames_1[0]["msg_seq"]
                    for idx, fr in enumerate(frames_1):
                        self.assertEqual(fr["msg_seq"], seq0)
                        self.assertEqual(fr["index"], idx)
                        if idx > 0:
                            self.assertEqual(fr["stream_msg_id"], "stream_bubble_1")
                    self.assertEqual(frames_1[-1]["input_state"], 10)
                    self.assertIn("第二段完整收尾喵", frames_1[-1]["content_raw"])
                    self.assertEqual(len(platform.sent_messages), 0)

                    prev_count = len(platform.stream_frames)
                    await platform.push_c2c_event("msg_s2", "OPENID_STRM_1", "STEER_ME_MID_STREAM", seq=3)
                    for _ in range(40):
                        if len(platform.stream_frames) > prev_count:
                            break
                        await asyncio.sleep(0.05)
                    await platform.push_c2c_event("msg_s3", "OPENID_STRM_1", "快换打DS-2", seq=4)
                    for _ in range(60):
                        new_frames = [f["payload"] for f in platform.stream_frames[prev_count:]]
                        b2_done = any(fr.get("msg_id") == "msg_s2" and fr.get("input_state") == 10 for fr in new_frames)
                        s3_done = any(
                            "快换打DS-2" in (fr.get("content_raw") or "") and fr.get("input_state") == 10
                            for fr in new_frames
                        ) or any(
                            "快换打DS-2" in ((m["payload"].get("markdown") or {}).get("content") or m["payload"].get("content", ""))
                            for m in platform.sent_messages
                        )
                        if b2_done and s3_done:
                            break
                        await asyncio.sleep(0.05)

                    new_frames = [f["payload"] for f in platform.stream_frames[prev_count:]]
                    self.assertTrue(any(fr.get("msg_id") == "msg_s2" and fr.get("input_state") == 10 for fr in new_frames))

                    await platform.push_c2c_event("msg_off", "OPENID_STRM_1", "/stream off", seq=5)
                    for _ in range(40):
                        if any("已关闭" in (m["payload"].get("content") or "") for m in platform.sent_messages):
                            break
                        await asyncio.sleep(0.05)
                    self.assertFalse(service.qq.effective_streaming_enabled)
                finally:
                    await service.stop()
            finally:
                await platform.stop()

    async def test_acp_per_model_persona_switching_and_session_isolation(self) -> None:
        mock_persona_acp = r'''
import json, sys
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

def emit(o):
    print(json.dumps(o, ensure_ascii=False), flush=True)

session_id = ""
sys_prompt = ""
cur_model = "gemini-4-neon-high"

for raw in sys.stdin:
    s = raw.strip()
    if not s:
        continue
    obj = json.loads(s)
    method = obj.get("method")
    rid = obj.get("id")
    params = obj.get("params") or {}
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"_meta": {"antigravity": {"systemPrompt": {"append": True}}}}}})
    elif method in ("session/new", "session/resume"):
        meta = ((params.get("_meta") or {}).get("antigravity") or {}).get("systemPrompt") or {}
        sys_prompt = str(meta.get("append") or "")
        if params.get("sessionId"):
            session_id = str(params["sessionId"])
        else:
            session_id = "conv-claude-001" if "克劳德" in sys_prompt else "conv-gemini-001"
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": session_id,
                "models": {
                    "availableModels": [
                        {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
                        {"modelId": "claude-sonnet-5-5-low", "name": "Claude Sonnet 5.5 (Low)"},
                        {"modelId": "claude-opus-5-5-high", "name": "Claude Opus 5.5 (High)"},
                    ]
                },
            },
        })
    elif method == "session/set_model":
        cur_model = str(params.get("modelId") or cur_model)
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method in ("session/set_mode", "session/set_config_option"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        who = "克劳德" if "克劳德" in sys_prompt else ("哈基米猫娘" if "哈基米猫娘" in sys_prompt else "NONE")
        txt = f"who={who}|sid={session_id}|model={cur_model}"
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": session_id, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": txt}}},
        })
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "mock_persona_acp.py"
            script.write_text(mock_persona_acp, encoding="utf-8")
            (root / "personas").mkdir()
            (root / "personas" / "gemini.md").write_text("# 角色设定：哈基米猫娘\n【身份】你是「哈基米猫娘」。", encoding="utf-8")
            (root / "personas" / "claude.md").write_text("# 角色设定：克劳德\n【身份】你是「克劳德」，圣女大小姐。", encoding="utf-8")

            cfg = AgyBridgeConfig(
                protocol="acp",
                workdir=str(root),
                idle_timeout_seconds=-1,
                prewarm_on_startup=False,
                sessions_file=str(root / "agy_sessions.json"),
                personas={
                    "gemini": "personas/gemini.md",
                    "claude": "personas/claude.md",
                },
            )
            runner = AcpRunner(cfg, command_override=[sys.executable, str(script)])
            try:
                r1 = await runner.ask("u1", "你好")
                self.assertTrue(r1.ok)
                self.assertIn("who=哈基米猫娘", r1.response)
                self.assertIn("sid=conv-gemini-001", r1.response)
                self.assertIn("哈基米猫娘", runner.active_persona_label("u1"))

                changed = await runner.set_model("u1", "claude-sonnet-5-5-low")
                self.assertTrue(changed)
                r2 = await runner.ask("u1", "你好")
                self.assertTrue(r2.ok)
                self.assertIn("who=克劳德", r2.response)
                self.assertIn("sid=conv-claude-001", r2.response)
                self.assertIn("model=claude-sonnet-5-5-low", r2.response)
                live_claude = runner._processes["u1"]

                changed2 = await runner.set_model("u1", "claude-opus-5-5-high")
                self.assertFalse(changed2)
                self.assertIs(runner._processes["u1"], live_claude)
                r3 = await runner.ask("u1", "继续")
                self.assertIn("who=克劳德", r3.response)
                self.assertIn("model=claude-opus-5-5-high", r3.response)

                await runner.reset("u1")
                self.assertIsNone(runner.get_conversation_id("u1"))

                changed3 = await runner.set_model("u1", "gemini-4-neon-high")
                self.assertTrue(changed3)
                self.assertEqual(runner.get_conversation_id("u1"), "conv-gemini-001")
                r4 = await runner.ask("u1", "回来了")
                self.assertIn("who=哈基米猫娘", r4.response)
                self.assertIn("sid=conv-gemini-001", r4.response)
            finally:
                await runner.shutdown()

    async def test_compact_silent_completion_sends_qq_ack(self) -> None:
        mock_compact_acp = r'''
import json, sys
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    rid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif method in ("session/new", "session/load"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "conv-compact-1"}})
    elif method in ("session/set_mode", "session/set_model", "session/set_config_option"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "mock_compact_acp.py"
            script.write_text(mock_compact_acp, encoding="utf-8")

            platform = _MockQQPlatform()
            await platform.start()
            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=["OPENID_COMPACT"],
                        inbound_media_dir=str(root / "inbound"),
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                        streaming_enabled=False,
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="acp",
                        workdir=str(root),
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=False,
                        progress_hint_seconds=0,
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        mcp_path="/mcp",
                        sessions_file=str(root / "data" / "agy_sessions.json"),
                    ),
                )
                service = AgyQQBridgeService(cfg, agy_command_override=[sys.executable, str(script)])
                await service.start()
                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                    await platform.push_c2c_event("msg_compact_1", "OPENID_COMPACT", "/compact", seq=1)
                    for _ in range(50):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertEqual(len(platform.sent_messages), 1)
                    payload = platform.sent_messages[0]["payload"]
                    sent_txt = payload.get("content") or (payload.get("markdown") or {}).get("content", "")
                    self.assertIn("上下文已压缩完成", sent_txt)
                finally:
                    await service.stop()
            finally:
                await platform.stop()

    async def test_dsh_acp_bridge_end_to_end_mcp_permission_models_and_callback(self) -> None:
        mock_dsh_acp_script = r'''
import json, sys, urllib.request, uuid
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

args = sys.argv[1:]
profile = args[args.index("--profile") + 1] if "--profile" in args else ""
patches = [args[i + 1] for i, a in enumerate(args) if a == "--patch" and i + 1 < len(args)]
patch_contents = []
for p in patches:
    try:
        with open(p, encoding="utf-8") as fh:
            patch_contents.append(fh.read())
    except Exception:
        patch_contents.append("")

mcp_url = ""
cur_model = '["deepseek-official","deepseek-v4-flash"]'
cur_effort = "high"
sessions = {}
closed_sessions = []

def _config_options():
    return [
        {
            "id": "model",
            "name": "Model",
            "category": "model",
            "type": "select",
            "currentValue": cur_model,
            "options": [
                {
                    "group": "deepseek-official",
                    "name": "DeepSeek",
                    "options": [
                        {"value": '["deepseek-official","deepseek-v4-flash"]', "name": "DeepSeek-V4-Flash"},
                        {"value": '["deepseek-official","deepseek-v4-pro"]', "name": "DeepSeek-V4-Pro"},
                    ],
                },
            ],
        },
        {
            "id": "reasoning_effort",
            "name": "Reasoning effort",
            "category": "thought_level",
            "type": "select",
            "currentValue": cur_effort,
            "options": [
                {"value": "off", "name": "Off"},
                {"value": "low", "name": "Low"},
                {"value": "high", "name": "High"},
                {"value": "max", "name": "Max"},
            ],
        },
    ]

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    if method == "initialize":
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "deepseek-harness-acp", "version": "0.0.1"},
                "agentCapabilities": {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"close": {}, "list": {}, "resume": {}}},
            },
        }), flush=True)
    elif method == "session/new":
        if "_meta" in params:
            print(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "_meta unsupported"}}), flush=True)
            continue
        servers = params.get("mcpServers") or []
        for s in servers:
            if s.get("type") == "http":
                assert isinstance(s.get("headers"), list), "DSH requires list of {name, value} headers"
                mcp_url = s["url"]
        sid = "dsh-sess-" + uuid.uuid4().hex[:6]
        sessions[sid] = True
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid, "configOptions": _config_options()}}), flush=True)
    elif method == "session/set_mode":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "mode unsupported"}}), flush=True)
    elif method == "session/set_config_option":
        cid = params.get("configId")
        val = params.get("value")
        if cid == "model":
            cur_model = val
        elif cid == "reasoning_effort":
            cur_effort = val
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": _config_options()}}), flush=True)
    elif method == "session/close":
        closed_sessions.append(params.get("sessionId"))
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}), flush=True)
    elif method == "session/prompt":
        sid = params.get("sessionId")
        text = "\n".join(b.get("text", "") for b in (params.get("prompt") or []) if isinstance(b, dict))
        if "截屏" in text and mcp_url:
            perm_id = 9001
            print(json.dumps({
                "jsonrpc": "2.0",
                "id": perm_id,
                "method": "session/request_permission",
                "params": {
                    "sessionId": sid,
                    "toolCall": {"toolCallId": "tc1", "title": "screen_capture"},
                    "options": [{"optionId": "allow-once", "name": "Allow", "kind": "allow_once"}],
                },
            }), flush=True)
            perm_resp = json.loads(sys.stdin.readline())
            assert perm_resp["result"]["outcome"]["optionId"] == "allow-once"
            print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "tool_call", "toolCallId": "tc1", "title": "screen_capture", "status": "in_progress"}}}), flush=True)
            req_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "screen_capture", "arguments": {"send_to_qq": True, "include_ocr": False}}}).encode("utf-8")
            req = urllib.request.Request(mcp_url, data=req_body, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as resp:
                resp.read()
            reply = f"DSH已通过HTTP-MCP截屏(profile={profile},model={cur_model},effort={cur_effort},patches={len(patches)},persona_ok={'哈基米' in ''.join(patch_contents)})"
        elif "[系统后台任务完成回调]" in text:
            reply = f"DSH收到后台回调(model={cur_model})"
        else:
            reply = f"DSH回复:{text}"

        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "usage_update", "used": 1200, "size": 64000}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}}), flush=True)
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mock_script = root / "mock_dsh_acp.py"
            mock_script.write_text(mock_dsh_acp_script, encoding="utf-8")
            persona_file = root / "deepseek.md"
            persona_file.write_text("# 角色设定：哈基米\n【身份】你是「哈基米」", encoding="utf-8")
            extra_patch = root / "extra.yml"
            extra_patch.write_text("- id: test\n", encoding="utf-8")

            platform = _MockQQPlatform(allow_stream_messages=True)
            await platform.start()
            base_url = f"http://127.0.0.1:{platform.http_port}"
            try:
                cfg = AppConfig(
                    qq_official=QQOfficialConfig(
                        app_id="APP1",
                        client_secret="SEC1",
                        allowed_openids=["OPENID_DSH"],
                        api_base_url=base_url,
                        token_url=f"{base_url}/app/getAppAccessToken",
                        streaming_enabled=True,
                        stream_throttle_ms=300,
                    ),
                    acp_bridge=AcpBridgeConfig(
                        backend="dsh",
                        dsh_profile="acp",
                        dsh_patch=str(extra_patch),
                        workdir=str(root),
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=True,
                        sessions_file=str(root / "data" / "acp_sessions.json"),
                        personas={"deepseek": str(persona_file)},
                    ),
                    arknights=ArknightsConfig(maa_dir=str(root / "maa"), mock_mode=True),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                )

                async def _fake_git_pull(_repo: Path) -> Any:
                    from mochipaw.bridge.lifecycle import GitUpdateResult

                    return GitUpdateResult(ok=True, updated=True, old_commit="aaa", new_commit="bbb", new_oneline="bbb test")

                plugin_sync_calls: list[bool] = []
                svc = AcpQQBridgeService(
                    config=cfg,
                    acp_command_override=[sys.executable, str(mock_script)],
                    repo_dir=root,
                    git_pull_override=_fake_git_pull,
                )
                self.assertEqual(svc.acp.backend, "dsh")
                self.assertFalse(svc.acp.supports_steering)
                await svc.start()
                await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                try:
                    await platform.push_c2c_event("m1", "OPENID_DSH", "/model", seq=1)
                    for _ in range(80):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    model_list_msg = platform.sent_messages[0]["payload"]["content"]
                    self.assertIn("DSH", model_list_msg)
                    self.assertIn("DeepSeek-V4-Pro", model_list_msg)
                    self.assertIn("off|low|high|max", model_list_msg)

                    await platform.push_c2c_event("m2", "OPENID_DSH", "/model 2", seq=2)
                    await platform.push_c2c_event("m3", "OPENID_DSH", "/effort max", seq=3)
                    for _ in range(80):
                        if len(platform.sent_messages) >= 3:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("DeepSeek-V4-Pro", platform.sent_messages[1]["payload"]["content"])
                    self.assertIn("max", platform.sent_messages[2]["payload"]["content"])

                    await platform.push_c2c_event("m4", "OPENID_DSH", "截屏给我看", seq=4)
                    for _ in range(100):
                        has_media = any("media" in m["payload"] for m in platform.sent_messages)
                        has_txt = any(
                            "DSH已通过HTTP-MCP截屏" in (f["payload"].get("content_raw") or "")
                            and f["payload"].get("input_state") == 10
                            for f in platform.stream_frames
                        )
                        if has_media and has_txt:
                            break
                        await asyncio.sleep(0.05)
                    stream_txt = " ".join((f["payload"].get("content_raw") or "") for f in platform.stream_frames)
                    self.assertIn("profile=acp", stream_txt)
                    self.assertIn("deepseek-v4-pro", stream_txt)
                    self.assertIn("effort=max", stream_txt)
                    self.assertIn("patches=2", stream_txt)
                    self.assertIn("persona_ok=True", stream_txt)
                    self.assertTrue(any("media" in m["payload"] for m in platform.sent_messages))

                    before_cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("m5", "OPENID_DSH", "/usage", seq=5)
                    for _ in range(60):
                        if len(platform.sent_messages) > before_cnt:
                            break
                        await asyncio.sleep(0.05)
                    usage_reply = platform.sent_messages[-1]["payload"]["content"]
                    self.assertIn("1,200 / 64,000 tokens", usage_reply)

                    async def _bg_job(rec: TaskRecord, _ev: asyncio.Event) -> str:
                        await asyncio.sleep(0.08)
                        rec.metadata["qq_openid"] = "OPENID_DSH"
                        return "DSH后台完成"

                    before_cb = len(platform.sent_messages)
                    svc.task_manager.start_background_task(
                        name="DSH背景任务",
                        runner=_bg_job,
                        ctx=SessionContext(session_id="mcp:acp-qq"),
                        exclusive=True,
                    )

                    def _msg_txt(m: dict[str, Any]) -> str:
                        pl = m.get("payload") or {}
                        md = pl.get("markdown") or {}
                        return str(md.get("content") or pl.get("content") or "")

                    for _ in range(80):
                        if any("DSH收到后台回调" in _msg_txt(m) for m in platform.sent_messages[before_cb:]):
                            break
                        await asyncio.sleep(0.05)
                    self.assertTrue(
                        any("DSH收到后台回调" in _msg_txt(m) for m in platform.sent_messages[before_cb:]),
                        f"Missing callback reply in {platform.sent_messages[before_cb:]}",
                    )

                    before_upd = len(platform.sent_messages)
                    await platform.push_c2c_event("m6", "OPENID_DSH", "/update", seq=6)
                    for _ in range(60):
                        if len(platform.sent_messages) > before_upd:
                            break
                        await asyncio.sleep(0.05)
                    upd_reply = platform.sent_messages[-1]["payload"]["content"]
                    self.assertIn("无需插件同步", upd_reply)
                    self.assertEqual(plugin_sync_calls, [])
                finally:
                    await svc.stop()
            finally:
                await platform.stop()

    async def test_acp_qq_bridge_live_hot_switch_between_agy_and_dsh(self) -> None:
        mock_agy_script = r'''
import json, sys
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

assert "acp" in sys.argv[1:]
sid = "agy-sess-1"
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}}), flush=True)
    elif method in ("session/new", "session/resume"):
        used_sid = params.get("sessionId") or sid
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": used_sid,
                "models": {
                    "currentModelId": "gemini-4-neon-high",
                    "availableModels": [{"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon"}],
                },
            },
        }), flush=True)
    elif method in ("session/set_mode", "session/set_model", "session/set_config_option"):
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}), flush=True)
    elif method == "session/prompt":
        cur_sid = params.get("sessionId") or sid
        txt = "\n".join(b.get("text", "") for b in (params.get("prompt") or []) if isinstance(b, dict))
        reply = f"AGY_REPLY:{cur_sid}:{txt}"
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": cur_sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}}), flush=True)
'''
        mock_dsh_script = r'''
import json, sys
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

assert "--profile" in sys.argv[1:]
sid = "dsh-sess-1"
mcp_url = ""
cur_model = '["deepseek-official","deepseek-v4-pro"]'
cur_effort = "high"

def _opts():
    return [
        {
            "id": "model",
            "category": "model",
            "currentValue": cur_model,
            "options": [
                {"value": '["deepseek-official","deepseek-v4-flash"]', "name": "DeepSeek-V4-Flash"},
                {"value": '["deepseek-official","deepseek-v4-pro"]', "name": "DeepSeek-V4-Pro"},
            ],
        },
        {
            "id": "reasoning_effort",
            "category": "thought_level",
            "currentValue": cur_effort,
            "options": [
                {"value": "off", "name": "Off"},
                {"value": "low", "name": "Low"},
                {"value": "high", "name": "High"},
                {"value": "max", "name": "Max"},
            ],
        },
    ]

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}}), flush=True)
    elif method in ("session/new", "session/resume"):
        for s in params.get("mcpServers") or []:
            if s.get("type") == "http":
                mcp_url = s["url"]
        used_sid = params.get("sessionId") or sid
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": used_sid, "configOptions": _opts()}}), flush=True)
    elif method == "session/close":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}), flush=True)
    elif method == "session/prompt":
        cur_sid = params.get("sessionId") or sid
        txt = "\n".join(b.get("text", "") for b in (params.get("prompt") or []) if isinstance(b, dict))
        reply = f"DSH_REPLY:{cur_sid}:{txt}|mcp={mcp_url}"
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": cur_sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}}), flush=True)
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy_script = root / "mock_agy.py"
            dsh_script = root / "mock_dsh.py"
            agy_script.write_text(mock_agy_script, encoding="utf-8")
            dsh_script.write_text(mock_dsh_script, encoding="utf-8")

            platform = _MockQQPlatform(allow_stream_messages=False)
            await platform.start()
            base_url = f"http://127.0.0.1:{platform.http_port}"
            try:
                cfg = AppConfig(
                    qq_official=QQOfficialConfig(
                        app_id="APP1",
                        client_secret="SEC1",
                        allowed_openids=["OPENID_HOT"],
                        api_base_url=base_url,
                        token_url=f"{base_url}/app/getAppAccessToken",
                        streaming_enabled=False,
                        markdown_mode="text",
                    ),
                    acp_bridge=AcpBridgeConfig(
                        backend="agy",
                        model="gemini-4-neon-high",
                        effort="high",
                        workdir=str(root),
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=True,
                        sessions_file=str(root / "data" / "acp_sessions.json"),
                    ),
                    arknights=ArknightsConfig(maa_dir=str(root / "maa"), mock_mode=True),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                )
                svc = AcpQQBridgeService(
                    config=cfg,
                    acp_command_overrides={
                        "agy": [sys.executable, str(agy_script)],
                        "dsh": [sys.executable, str(dsh_script)],
                    },
                    repo_dir=root,
                )
                await svc.start()
                await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                mcp_port_before = svc.mcp_server.bound_port
                try:
                    def _msg_txt(m: dict[str, Any]) -> str:
                        pl = m.get("payload") or {}
                        md = pl.get("markdown") or {}
                        return str(md.get("content") or pl.get("content") or "")

                    await platform.push_c2c_event("h1", "OPENID_HOT", "你好AGY", seq=1)
                    for _ in range(80):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    first_reply = _msg_txt(platform.sent_messages[-1])
                    self.assertIn("AGY_REPLY:agy-sess-1:", first_reply)
                    self.assertIn("你好AGY", first_reply)

                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h2", "OPENID_HOT", "/backend", seq=2)
                    for _ in range(60):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    q_txt = _msg_txt(platform.sent_messages[-1])
                    self.assertIn("当前 Agent 后端：AGY", q_txt)
                    self.assertIn("dsh — DeepSeek Harness（✅ 可用）", q_txt)

                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h3", "OPENID_HOT", "/backend invalid_one", seq=3)
                    for _ in range(60):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("不支持的后端", _msg_txt(platform.sent_messages[-1]))

                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h4", "OPENID_HOT", "/backend dsh", seq=4)
                    for _ in range(80):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    sw_txt = _msg_txt(platform.sent_messages[-1])
                    self.assertIn("AGY → DSH", sw_txt)
                    self.assertTrue(svc.acp.is_process_warm("OPENID_HOT"))
                    self.assertEqual(svc.acp.effective_backend("OPENID_HOT"), "dsh")
                    self.assertEqual(svc.mcp_server.bound_port, mcp_port_before)

                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h5", "OPENID_HOT", "/model", seq=5)
                    for _ in range(60):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    m_txt = _msg_txt(platform.sent_messages[-1])
                    self.assertIn("当前模型（DSH）", m_txt)
                    self.assertIn("DeepSeek-V4-Pro", m_txt)

                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h6", "OPENID_HOT", "你好DSH", seq=6)
                    for _ in range(80):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    dsh_reply = _msg_txt(platform.sent_messages[-1])
                    self.assertIn("DSH_REPLY:dsh-sess-1:", dsh_reply)
                    self.assertIn("你好DSH", dsh_reply)
                    self.assertIn(f"mcp=http://127.0.0.1:{mcp_port_before}/mcp", dsh_reply)

                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h7", "OPENID_HOT", "/status detail", seq=7)
                    for _ in range(60):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    st_txt = _msg_txt(platform.sent_messages[-1])
                    self.assertIn("DSH 会话:", st_txt)
                    self.assertIn("ACP 顺序执行", st_txt)

                    svc.acp._busy_keys.add("OPENID_HOT")
                    try:
                        cnt = len(platform.sent_messages)
                        await platform.push_c2c_event("h8", "OPENID_HOT", "/backend agy", seq=8)
                        for _ in range(60):
                            if len(platform.sent_messages) > cnt:
                                break
                            await asyncio.sleep(0.05)
                        self.assertIn("正在进行的推理轮次", _msg_txt(platform.sent_messages[-1]))
                    finally:
                        svc.acp._busy_keys.discard("OPENID_HOT")

                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h9", "OPENID_HOT", "/backend agy", seq=9)
                    for _ in range(80):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("DSH → AGY", _msg_txt(platform.sent_messages[-1]))

                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h10", "OPENID_HOT", "回来了", seq=10)
                    for _ in range(80):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    back_reply = _msg_txt(platform.sent_messages[-1])
                    self.assertIn("AGY_REPLY:agy-sess-1:", back_reply)
                    self.assertIn("回来了", back_reply)

                    svc.acp._command_overrides_by_backend["dsh"] = [sys.executable, "-c", "import sys; sys.exit(2)"]
                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h11", "OPENID_HOT", "/backend dsh", seq=11)
                    for _ in range(80):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    err_txt = _msg_txt(platform.sent_messages[-1])
                    self.assertIn("切换后端失败", err_txt)
                    self.assertIn("已自动保留原后端 AGY", err_txt)
                    self.assertEqual(svc.acp.effective_backend("OPENID_HOT"), "agy")
                finally:
                    await svc.stop()
            finally:
                await platform.stop()

    async def test_agy_model_list_not_clobbered_by_config_options_and_uses_set_model(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rpc_log = root / "rpc_calls.jsonl"
            mock_agy_1525 = root / "mock_agy_1525.py"
            full_models = [
                ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
                ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
                ("gemini-4-neon-medium", "Gemini 4 Neon (Medium)"),
                ("gemini-4-neon-low", "Gemini 4 Neon (Low)"),
                ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
                ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
                ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
                ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
                ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
                ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
            ]
            mock_agy_1525.write_text(
                f'''import json, sys
from pathlib import Path

log_file = Path({str(rpc_log)!r})
FULL_MODELS = {full_models!r}
args = sys.argv[1:]
if "models" in args:
    print("Fetching available models...", file=sys.stderr, flush=True)
    for slug, disp in FULL_MODELS:
        print(f"{{slug}}\\t{{disp}}", flush=True)
    sys.exit(0)
if "-p" in args and "/model" in args:
    print("gemini-4-neon-high\\tGemini 4 Neon (High)", flush=True)
    sys.exit(0)

base_config_options = [
    {{
        "id": "model",
        "name": "Model",
        "category": "model",
        "type": "select",
        "currentValue": "gemini-4-neon",
        "options": [
            {{"value": "gemini-4-neon", "name": "Gemini 4 Neon"}},
            {{"value": "gemini-4-carbon", "name": "Gemini 4 Carbon"}},
            {{"value": "claude-opus-5-5", "name": "Claude Opus 5.5"}},
            {{"value": "claude-sonnet-5-5", "name": "Claude Sonnet 5.5"}},
        ],
    }},
    {{
        "id": "thought_level",
        "name": "Thinking Level",
        "category": "thought_level",
        "type": "select",
        "currentValue": "high",
        "options": [
            {{"value": "low", "name": "Low"}},
            {{"value": "medium", "name": "Medium"}},
            {{"value": "high", "name": "High"}},
            {{"value": "xhigh", "name": "Extra"}},
        ],
    }},
]

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {{}}
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"method": method, "params": params}}, ensure_ascii=False) + "\\n")

    if method == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"protocolVersion": 1}}}}), flush=True)
    elif method in ("session/new", "session/resume"):
        sid = params.get("sessionId") or "agy-1525-sess"
        print(json.dumps({{
            "jsonrpc": "2.0",
            "id": rid,
            "result": {{
                "sessionId": sid,
                "configOptions": base_config_options,
                "models": {{
                    "currentModelId": "gemini-4-neon-high",
                    "availableModels": [{{"modelId": s, "name": d}} for s, d in FULL_MODELS],
                }},
            }},
        }}), flush=True)
        print(json.dumps({{
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {{"sessionId": sid, "update": {{"sessionUpdate": "config_option_update", "configOptions": base_config_options}}}},
        }}), flush=True)
    elif method == "session/set_config_option":
        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"configOptions": base_config_options}}}}), flush=True)
    elif method in ("session/set_mode", "session/set_model"):
        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{}}}}), flush=True)
''',
                encoding="utf-8",
            )

            cfg = AppConfig(
                qq_official=QQOfficialConfig(app_id="APP1", client_secret="SEC1", allowed_openids=["U_AGY"]),
                acp_bridge=AcpBridgeConfig(
                    backend="agy",
                    workdir=str(root),
                    idle_timeout_seconds=-1,
                    prewarm_on_startup=False,
                    sessions_file=str(root / "data" / "acp_sessions.json"),
                ),
                arknights=ArknightsConfig(maa_dir=str(root / "maa"), mock_mode=True),
                runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
            )
            svc = AcpQQBridgeService(
                config=cfg,
                acp_command_overrides={"agy": [sys.executable, str(mock_agy_1525)]},
                repo_dir=root,
            )
            try:
                await svc.acp.prewarm("U_AGY")
                await asyncio.sleep(0.05)
                self.assertEqual(len(svc.acp._cached_models_by_backend["agy"]), 10)
                live = svc.acp._processes["U_AGY"]
                self.assertEqual(len(live.available_models), 10)
                self.assertEqual(live.model_config_id, "")

                list_msg = await svc._handle_quick_command(OfficialQQMessage(msg_id="m1", user_openid="U_AGY", text="/model"))
                assert list_msg is not None
                self.assertIn("9. Claude Sonnet 5.5 (Medium)", list_msg)
                self.assertIn("10. Claude Sonnet 5.5 (High)", list_msg)

                eff_msg = await svc._handle_quick_command(OfficialQQMessage(msg_id="m2", user_openid="U_AGY", text="/effort xhigh"))
                assert eff_msg is not None
                self.assertIn("xhigh", eff_msg)
                self.assertEqual(len(svc.acp._cached_models_by_backend["agy"]), 10)
                self.assertEqual(len(svc.acp._processes["U_AGY"].available_models), 10)

                sel2 = await svc._handle_quick_command(OfficialQQMessage(msg_id="m3", user_openid="U_AGY", text="/model 2"))
                assert sel2 is not None
                self.assertIn("Gemini 4 Neon (XHigh) [gemini-4-neon-xhigh]", sel2)
                self.assertNotIn("Carbon", sel2)

                sel9 = await svc._handle_quick_command(OfficialQQMessage(msg_id="m4", user_openid="U_AGY", text="/model 9"))
                assert sel9 is not None
                self.assertNotIn("超出范围", sel9)
                self.assertIn("Claude Sonnet 5.5 (Medium) [claude-sonnet-5-5-medium]", sel9)

                recorded = [json.loads(ln) for ln in rpc_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                set_model_calls = [c for c in recorded if c["method"] == "session/set_model"]
                bad_cfg_model_calls = [
                    c for c in recorded if c["method"] == "session/set_config_option" and c["params"].get("configId") == "model"
                ]
                self.assertEqual(bad_cfg_model_calls, [])
                self.assertTrue(any(c["params"].get("modelId") == "gemini-4-neon-xhigh" for c in set_model_calls))
            finally:
                await svc.acp.shutdown()

    async def test_dsh_auto_prefers_deepseek_account_when_no_api_key(self) -> None:
        avail = [
            ('["deepseek-official","deepseek-v4-flash"]', "deepseek-v4-flash (DeepSeek)"),
            ('["deepseek-account","deepseek-flash"]', "DeepSeek-V4.1-Flash (DeepSeek Account)"),
            ('["deepseek-account","deepseek-v4-pro"]', "DeepSeek-V4-Pro (DeepSeek Account)"),
        ]
        self.assertEqual(
            select_dsh_account_fallback_model(avail, '["deepseek-official","deepseek-v4-flash"]', {}),
            '["deepseek-account","deepseek-flash"]',
        )
        self.assertEqual(
            select_dsh_account_fallback_model(avail, '["deepseek-official","deepseek-v4-pro"]', {}),
            '["deepseek-account","deepseek-v4-pro"]',
        )
        self.assertEqual(
            select_dsh_account_fallback_model(
                avail,
                '["deepseek-official","deepseek-v4-flash"]',
                {"DEEPSEEK_API_KEY": "sk-test-123"},
            ),
            "",
        )
        self.assertEqual(
            select_dsh_account_fallback_model(
                [('["deepseek-official","deepseek-v4-flash"]', "deepseek-v4-flash")],
                '["deepseek-official","deepseek-v4-flash"]',
                {},
            ),
            "",
        )

        mock_dsh = r'''
import json, sys
cur_model = '["deepseek-official","deepseek-v4-flash"]'
def _opts():
    return [{
        "id": "model",
        "category": "model",
        "currentValue": cur_model,
        "options": [
            {
                "group": "deepseek-official",
                "name": "DeepSeek",
                "options": [{"value": '["deepseek-official","deepseek-v4-flash"]', "name": "deepseek-v4-flash"}],
            },
            {
                "group": "deepseek-account",
                "name": "DeepSeek Account",
                "options": [
                    {"value": '["deepseek-account","deepseek-flash"]', "name": "DeepSeek-V4.1-Flash"},
                    {"value": '["deepseek-account","deepseek-v4-pro"]', "name": "DeepSeek-V4-Pro"},
                ],
            },
        ],
    }]

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}}), flush=True)
    elif method == "session/new":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "dsh-acc-1", "configOptions": _opts()}}), flush=True)
    elif method == "session/set_config_option":
        if params.get("configId") == "model":
            cur_model = params.get("value")
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": _opts()}}), flush=True)
    elif method == "session/close":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}), flush=True)
    elif method == "session/prompt":
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "dsh-acc-1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"MODEL={cur_model}"}}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}}), flush=True)
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "mock_dsh_account.py"
            script.write_text(mock_dsh, encoding="utf-8")
            cfg = AcpBridgeConfig(
                backend="dsh",
                workdir=str(root),
                idle_timeout_seconds=-1,
                prewarm_on_startup=False,
                sessions_file=str(root / "data" / "acp_sessions.json"),
            )
            cleaned_env = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
            with mock.patch.dict(os.environ, cleaned_env, clear=True):
                runner = AcpRunner(cfg, command_overrides_by_backend={"dsh": [sys.executable, str(script)]})
                try:
                    await runner.prewarm("U_ACC")
                    def_slug, def_disp = await runner.get_default_model(session_key="U_ACC")
                    self.assertEqual(def_slug, '["deepseek-account","deepseek-flash"]')
                    self.assertIn("DeepSeek-V4.1-Flash", def_disp)
                    turn = await runner.ask("U_ACC", "ping")
                    self.assertTrue(turn.ok)
                    self.assertEqual(turn.response, 'MODEL=["deepseek-account","deepseek-flash"]')
                finally:
                    await runner.shutdown()


if __name__ == "__main__":
    unittest.main()
