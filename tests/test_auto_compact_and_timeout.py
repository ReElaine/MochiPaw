from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

from mochipaw.bot.qq_official import OfficialQQMessage
from mochipaw.bridge.acp_runner import (
    AcpRunner,
    infer_agy_context_window,
    read_agy_transcript_context_usage,
)
from mochipaw.bridge.service import AgyQQBridgeService
from mochipaw.config import AcpBridgeConfig, AgyBridgeConfig, AppConfig, ArknightsConfig, QQOfficialConfig, RuntimeConfig
from tests.qq_bridge_fixtures import _MockQQPlatform


class AutoCompactAndTimeoutTests(unittest.IsolatedAsyncioTestCase):
    def test_read_agy_transcript_context_usage_planner_and_checkpoint(self) -> None:
        self.assertEqual(infer_agy_context_window("claude-opus-5-5-high"), 200_000)
        self.assertEqual(infer_agy_context_window("gemini-3-pro"), 1_000_000)
        self.assertEqual(infer_agy_context_window("gemini-4-neon-xhigh"), 512_000)
        self.assertIsNone(read_agy_transcript_context_usage("../escape"))

        with tempfile.TemporaryDirectory() as td:
            brain = Path(td) / "brain"
            cid = "11111111-2222-3333-4444-555555555555"
            log_path = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
            log_path.parent.mkdir(parents=True, exist_ok=True)

            filler = json.dumps({"type": "GENERIC", "text": "x" * 1024})
            lines = [filler for _ in range(300)]
            lines.append(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 2500,
                        "cache_read_tokens": 280000,
                        "output_tokens": 400,
                    }
                )
            )
            log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.assertEqual(
                read_agy_transcript_context_usage(cid, brain_roots=[brain]),
                (282500, 512_000),
            )

            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "CHECKPOINT",
                            "model": "gemini-4-neon-xhigh",
                            "input_tokens": 3000,
                            "cache_read_tokens": 280000,
                            "output_tokens": 4200,
                        }
                    )
                    + "\n"
                )
            self.assertEqual(
                read_agy_transcript_context_usage(cid, brain_roots=[brain]),
                (4200, 512_000),
            )

            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "model": "claude-opus-5-5-high",
                            "input_tokens": 1200,
                            "cache_read_tokens": 15000,
                        }
                    )
                    + "\n"
                )
            self.assertEqual(
                read_agy_transcript_context_usage(cid, brain_roots=[brain]),
                (16200, 200_000),
            )

    async def test_acp_progress_aware_timeout_and_session_cancel(self) -> None:
        mock_timeout_acp = r'''
import json, sys, threading, time
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

events_path = Path(sys.argv[1])
def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

active_rid = None
active_cancel = None

def run_prompt(rid, txt, cancel_ev):
    if "progress" in txt:
        for i in range(4):
            time.sleep(0.15)
            emit({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "sid-to-1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"step{i} "}}}})
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    elif "stall" in txt:
        cancel_ev.wait(timeout=5.0)
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
    elif "hung" in txt:
        time.sleep(5.0)
    else:
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "sid-to-1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ALIVE"}}}})
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif method in ("session/new", "session/resume"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "sid-to-1"}})
    elif method in ("session/set_mode", "session/set_model", "session/set_config_option"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/cancel":
        with events_path.open("a", encoding="utf-8") as fh:
            fh.write("CANCEL_RECEIVED\n")
        if active_cancel is not None:
            active_cancel.set()
    elif method == "session/prompt":
        txt = (params.get("prompt") or [{}])[0].get("text", "")
        active_rid = rid
        active_cancel = threading.Event()
        threading.Thread(target=run_prompt, args=(rid, txt, active_cancel), daemon=True).start()
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "mock_timeout_acp.py"
            events_file = root / "events.txt"
            script.write_text(mock_timeout_acp, encoding="utf-8")
            cfg = AcpBridgeConfig(
                protocol="acp",
                workdir=str(root),
                idle_timeout_seconds=-1,
                prewarm_on_startup=False,
                turn_timeout_seconds=0.35,
                turn_max_wall_seconds=5.0,
                sessions_file=str(root / "data" / "acp_sessions.json"),
            )
            runner = AcpRunner(cfg, command_override=[sys.executable, str(script), str(events_file)])
            try:
                res_prog = await runner.ask("U_TO", "progress")
                self.assertTrue(res_prog.ok)
                self.assertIn("step3", res_prog.response)
                pid_warm = runner._processes["U_TO"].proc.pid

                with self.assertRaises(asyncio.TimeoutError) as ctx:
                    await runner.ask("U_TO", "stall")
                self.assertIn("空闲超时", str(ctx.exception))
                self.assertIn("CANCEL_RECEIVED", events_file.read_text(encoding="utf-8"))
                self.assertIn("U_TO", runner._processes)
                self.assertEqual(runner._processes["U_TO"].proc.pid, pid_warm)
                self.assertFalse(runner.is_busy("U_TO"))

                with self.assertRaises(asyncio.TimeoutError):
                    await runner._ask_acp("U_TO", "hung", cancel_grace_seconds=0.15)
                self.assertNotIn("U_TO", runner._processes)
                res_recovered = await runner.ask("U_TO", "ping")
                self.assertTrue(res_recovered.ok)
                self.assertEqual(res_recovered.response, "ALIVE")
            finally:
                await runner.shutdown()

    async def test_warm_cache_auto_compact_and_user_followup_cancel(self) -> None:
        mock_ac_acp = r'''
import json, sys
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

log_file = Path(sys.argv[1])
transcript_file = Path(sys.argv[2])
transcript_file.parent.mkdir(parents=True, exist_ok=True)

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif method in ("session/new", "session/resume"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "conv-ac-1"}})
    elif method in ("session/set_mode", "session/set_model", "session/set_config_option"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        txt = (params.get("prompt") or [{}])[0].get("text", "")
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(txt + "\n")
        if txt.strip() == "/compact":
            with transcript_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "type": "CHECKPOINT",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 3000,
                    "cache_read_tokens": 297000,
                    "output_tokens": 12000,
                }) + "\n")
            emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        else:
            emit({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": "conv-ac-1",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"OK:{txt}"}},
            }})
            emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = root / "brain"
            cid = "conv-ac-1"
            transcript_path = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
            transcript_path.parent.mkdir(parents=True, exist_ok=True)
            transcript_path.write_text(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 3000,
                        "cache_read_tokens": 297000,
                        "output_tokens": 500,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            prompt_log = root / "prompts.txt"
            script = root / "mock_ac_acp.py"
            script.write_text(mock_ac_acp, encoding="utf-8")

            platform = _MockQQPlatform()
            await platform.start()
            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=["OPENID_AC"],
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
                        sessions_file=str(root / "data" / "acp_sessions.json"),
                        auto_compact_enabled=True,
                        auto_compact_threshold_tokens=260000,
                        auto_compact_threshold_ratio=0.55,
                        auto_compact_idle_delay_seconds=0.35,
                        auto_compact_cooldown_seconds=600,
                        auto_compact_notify=True,
                    ),
                )
                service = AgyQQBridgeService(
                    cfg,
                    agy_command_override=[sys.executable, str(script), str(prompt_log), str(transcript_path)],
                    agy_brain_roots=[brain],
                )
                await service.start()
                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)

                    await platform.push_c2c_event("msg_ac_1", "OPENID_AC", "第一句", seq=1)
                    for _ in range(80):
                        if len(platform.sent_messages) >= 1 and "OPENID_AC" in service._auto_compact_tasks:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("OPENID_AC", service._auto_compact_tasks)

                    await asyncio.sleep(0.08)
                    await platform.push_c2c_event("msg_ac_2", "OPENID_AC", "第二句", seq=2)

                    for _ in range(80):
                        texts = [
                            (m["payload"].get("content") or (m["payload"].get("markdown") or {}).get("content", ""))
                            for m in platform.sent_messages
                        ]
                        if any("已趁热缓存自动压缩上下文" in t for t in texts):
                            break
                        await asyncio.sleep(0.05)

                    sent_texts = [
                        (m["payload"].get("content") or (m["payload"].get("markdown") or {}).get("content", ""))
                        for m in platform.sent_messages
                    ]
                    ac_notices = [t for t in sent_texts if "已趁热缓存自动压缩上下文" in t]
                    self.assertEqual(len(ac_notices), 1)
                    self.assertIn("300k → 12.0k", ac_notices[0])

                    prompts_seen = prompt_log.read_text(encoding="utf-8").splitlines()
                    self.assertEqual(len(prompts_seen), 3)
                    self.assertRegex(prompts_seen[0], r"^\[QQ私聊 \d{2}-\d{2} \d{2}:\d{2}\] 第一句$")
                    self.assertRegex(prompts_seen[1], r"^\[QQ私聊 \d{2}-\d{2} \d{2}:\d{2}\] 第二句$")
                    self.assertEqual(prompts_seen[2], "/compact")

                    st_txt = await service._handle_quick_command(
                        OfficialQQMessage(msg_id="q1", user_openid="OPENID_AC", text="/status")
                    )
                    assert st_txt is not None
                    self.assertIn("12,000 / 512,000", st_txt)

                    st_detail = await service._handle_quick_command(
                        OfficialQQMessage(msg_id="q1d", user_openid="OPENID_AC", text="/status detail")
                    )
                    assert st_detail is not None
                    self.assertIn("自动压缩: 开启", st_detail)
                    self.assertIn("12,000 / 512,000", st_detail)

                    ac_info = await service._handle_quick_command(
                        OfficialQQMessage(msg_id="q2", user_openid="OPENID_AC", text="/autocompact")
                    )
                    assert ac_info is not None
                    self.assertIn("最近记录", ac_info)
                    self.assertIn("300k → 12.0k", ac_info)

                    ac_off = await service._handle_quick_command(
                        OfficialQQMessage(msg_id="q3", user_openid="OPENID_AC", text="/autocompact off")
                    )
                    assert ac_off is not None
                    self.assertFalse(service.is_auto_compact_enabled("OPENID_AC"))

                    ac_on = await service._handle_quick_command(
                        OfficialQQMessage(msg_id="q4", user_openid="OPENID_AC", text="/autocompact on")
                    )
                    assert ac_on is not None
                    self.assertTrue(service.is_auto_compact_enabled("OPENID_AC"))
                finally:
                    await service.stop()
            finally:
                await platform.stop()

    async def test_auto_compact_default_silent_manual_feedback_and_critical_error_alert(self) -> None:
        mock_ac_acp = r'''
import json, sys
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

log_file = Path(sys.argv[1])
transcript_file = Path(sys.argv[2])
mode_file = Path(sys.argv[3])
transcript_file.parent.mkdir(parents=True, exist_ok=True)

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif method in ("session/new", "session/resume"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "conv-ac-silent"}})
    elif method in ("session/set_mode", "session/set_model", "session/set_config_option"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        txt = (params.get("prompt") or [{}])[0].get("text", "")
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(txt + "\n")
        if txt.strip() == "/compact":
            mode = mode_file.read_text(encoding="utf-8").strip() if mode_file.exists() else "ok"
            if mode == "transient_error":
                emit({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "temporary upstream timeout"}})
            elif mode == "fatal_error":
                emit({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "maximum context length exceeded"}})
            else:
                with transcript_file.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "type": "CHECKPOINT",
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 3000,
                        "cache_read_tokens": 297000,
                        "output_tokens": 12000,
                    }) + "\n")
                emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        else:
            emit({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": "conv-ac-silent",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"OK:{txt}"}},
            }})
            emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = root / "brain"
            cid = "conv-ac-silent"
            transcript_path = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
            transcript_path.parent.mkdir(parents=True, exist_ok=True)
            transcript_path.write_text(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 3000,
                        "cache_read_tokens": 297000,
                        "output_tokens": 500,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            prompt_log = root / "prompts.txt"
            mode_file = root / "compact_mode.txt"
            mode_file.write_text("ok", encoding="utf-8")
            script = root / "mock_ac_silent.py"
            script.write_text(mock_ac_acp, encoding="utf-8")

            platform = _MockQQPlatform()
            await platform.start()
            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020002",
                        client_secret="secret_def",
                        allowed_openids=["OPENID_SILENT"],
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
                        sessions_file=str(root / "data" / "acp_sessions.json"),
                        auto_compact_enabled=True,
                        auto_compact_threshold_tokens=260000,
                        auto_compact_threshold_ratio=0.55,
                        auto_compact_idle_delay_seconds=0.12,
                        auto_compact_cooldown_seconds=0,
                        # Intentionally omit auto_compact_notify to verify default False
                    ),
                )
                self.assertFalse(cfg.acp_bridge.auto_compact_notify)
                service = AgyQQBridgeService(
                    cfg,
                    agy_command_override=[sys.executable, str(script), str(prompt_log), str(transcript_path), str(mode_file)],
                    agy_brain_roots=[brain],
                )
                await service.start()
                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)

                    # 1. Default silent auto-compact executes without sending start or completion notice.
                    with self.assertLogs("mochipaw.bridge.service", level="INFO") as logs:
                        await platform.push_c2c_event("msg_s1", "OPENID_SILENT", "聊聊近况", seq=1)
                        for _ in range(80):
                            if "OPENID_SILENT" in service._auto_compact_last_summary:
                                break
                            await asyncio.sleep(0.05)
                    self.assertIn("OPENID_SILENT", service._auto_compact_last_summary)
                    self.assertIn("300k → 12.0k", service._auto_compact_last_summary["OPENID_SILENT"])
                    self.assertTrue(any("Warm-cache auto-compact succeeded" in ln for ln in logs.output))

                    sent_texts = [
                        (m["payload"].get("content") or (m["payload"].get("markdown") or {}).get("content", ""))
                        for m in platform.sent_messages
                    ]
                    self.assertEqual(len(sent_texts), 1)
                    self.assertIn("OK:", sent_texts[0])
                    self.assertFalse(any("自动压缩" in t for t in sent_texts))

                    # /autocompact status shows silent notify state + preserved summary
                    ac_info = await service._handle_quick_command(
                        OfficialQQMessage(msg_id="qs1", user_openid="OPENID_SILENT", text="/autocompact")
                    )
                    assert ac_info is not None
                    self.assertIn("完成通知：关闭", ac_info)
                    self.assertIn("最近记录", ac_info)
                    self.assertIn("300k → 12.0k", ac_info)

                    ac_on = await service._handle_quick_command(
                        OfficialQQMessage(msg_id="qs2", user_openid="OPENID_SILENT", text="/autocompact on")
                    )
                    assert ac_on is not None
                    self.assertIn("已开启空闲自动压缩", ac_on)

                    # 2. Manual triggers (/autocompact now & /compact) keep their normal feedback.
                    manual_now = await service._handle_quick_command(
                        OfficialQQMessage(msg_id="qs3", user_openid="OPENID_SILENT", text="/autocompact now")
                    )
                    assert manual_now is not None
                    self.assertIn("已趁热缓存自动压缩上下文", manual_now)

                    before_manual_cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("msg_s_manual", "OPENID_SILENT", "/compact", seq=2)
                    for _ in range(80):
                        if len(platform.sent_messages) > before_manual_cnt:
                            break
                        await asyncio.sleep(0.05)
                    self.assertGreater(len(platform.sent_messages), before_manual_cnt)
                    last_manual = (
                        platform.sent_messages[-1]["payload"].get("content")
                        or (platform.sent_messages[-1]["payload"].get("markdown") or {}).get("content", "")
                    )
                    self.assertIn("上下文已压缩完成", last_manual)

                    # 3. Non-fatal transient auto-compact error stays silent in chat (still logged & recorded).
                    with transcript_path.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "type": "PLANNER_RESPONSE",
                            "model": "gemini-4-neon-xhigh",
                            "input_tokens": 3000,
                            "cache_read_tokens": 297000,
                            "output_tokens": 500,
                        }) + "\n")
                    mode_file.write_text("transient_error", encoding="utf-8")
                    count_before_transient = len(platform.sent_messages)
                    await platform.push_c2c_event("msg_s_t", "OPENID_SILENT", "测试偶发波动", seq=3)
                    for _ in range(80):
                        if "自动压缩失败" in service._auto_compact_last_summary.get("OPENID_SILENT", ""):
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("temporary upstream timeout", service._auto_compact_last_summary.get("OPENID_SILENT", ""))
                    await asyncio.sleep(0.15)
                    # Only the normal chat reply was sent; no alert for non-fatal moderate-usage error.
                    self.assertEqual(len(platform.sent_messages), count_before_transient + 1)

                    # 4. Conversation-affecting auto-compact failure DOES alert the user even when silent.
                    mode_file.write_text("fatal_error", encoding="utf-8")
                    count_before_fatal = len(platform.sent_messages)
                    await platform.push_c2c_event("msg_s_f", "OPENID_SILENT", "测试超限失败", seq=4)
                    for _ in range(80):
                        if len(platform.sent_messages) >= count_before_fatal + 2:
                            break
                        await asyncio.sleep(0.05)
                    self.assertEqual(len(platform.sent_messages), count_before_fatal + 2)
                    fatal_msg = (
                        platform.sent_messages[-1]["payload"].get("content")
                        or (platform.sent_messages[-1]["payload"].get("markdown") or {}).get("content", "")
                    )
                    self.assertIn("上下文自动压缩失败，可能影响当前对话", fatal_msg)
                    self.assertIn("maximum context length exceeded", fatal_msg)
                finally:
                    await service.stop()
            finally:
                await platform.stop()


if __name__ == "__main__":
    unittest.main()
