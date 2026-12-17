from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mochipaw.bot.qq_official import OfficialQQMessage
from mochipaw.bridge.acp_runner import AcpRunner
from mochipaw.bridge.codex_app_server import (
    build_codex_app_server_command,
    build_codex_subprocess_env,
    detect_codex_install_kind,
    format_codex_usage_summary,
    parse_codex_account_usage,
    parse_codex_models_catalog,
    resolve_codex_base_command,
    resolve_codex_binary,
)
from mochipaw.bridge.service import AcpQQBridgeService
from mochipaw.config import AcpBridgeConfig, AppConfig, ArknightsConfig, QQOfficialConfig, RuntimeConfig


MOCK_CODEX_APP_SERVER_SCRIPT = r"""
import json, os, sys, threading, time, urllib.request
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

args = sys.argv[1:]
write_lock = threading.Lock()
state_file = os.environ.get("MOCK_CODEX_STATE_FILE", "")
if state_file:
    Path = __import__("pathlib").Path
    Path(state_file).write_text(json.dumps({"argv": args, "has_token": bool(os.environ.get("MOCHIPAW_MCP_TOKEN"))}), encoding="utf-8")

def extract_mcp_url():
    for idx, tok in enumerate(args):
        if tok == "-c" and idx + 1 < len(args):
            kv = args[idx + 1]
            if kv.startswith("mcp_servers.mochipaw.url="):
                return json.loads(kv.split("=", 1)[1])
    return ""

mcp_url = extract_mcp_url()
token = os.environ.get("MOCHIPAW_MCP_TOKEN", "")
thread_id = "th-codex-001"
turn_counter = 0
active_cancel = None
active_steers = []
recorded_dev_inst = ""

def send(obj):
    with write_lock:
        sys.stdout.write(json.dumps(obj, ensure_ascii=True) + "\n")
        sys.stdout.flush()

def run_turn_worker(turn_id, prompt_text, model_name, effort_name, cancel_ev):
    global active_cancel
    # Emit turn/started
    send({"method": "turn/started", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "inProgress"}}})

    if "慢一点" in prompt_text or "中途插话" in prompt_text:
        send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "msg-1", "delta": "正在处理前半段..."}})
        for _ in range(40):
            if cancel_ev.is_set():
                send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "interrupted", "items": []}}})
                active_cancel = None
                return
            if active_steers:
                steered_prompt = active_steers.pop(0)
                send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "msg-2", "delta": f"已按插话调整：{steered_prompt}"}})
                send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "agentMessage", "id": "msg-2", "text": f"已按插话调整：{steered_prompt}", "phase": "final_answer"}}})
                send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed", "items": []}}})
                active_cancel = None
                return
            time.sleep(0.05)

    if "截屏" in prompt_text and mcp_url:
        send({"method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "mcpToolCall", "id": "tc-1", "server": "mochipaw", "tool": "screen_capture", "status": "inProgress"}}})
        req_body = json.dumps({
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "screen_capture", "arguments": {"send_to_qq": True, "draw_grid": False, "include_ocr": False}},
        }).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(mcp_url, data=req_body, headers=headers, method="POST")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=10) as resp:
            resp.read()
        send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "mcpToolCall", "id": "tc-1", "server": "mochipaw", "tool": "screen_capture", "status": "completed"}}})
        reply = f"Codex已通过MCP截屏（thread={thread_id}, model={model_name}, effort={effort_name}）"
    else:
        has_rules = "MochiPaw 操作守则" in recorded_dev_inst
        reply = f"Codex回复: {prompt_text} (thread={thread_id}, model={model_name}, effort={effort_name}, rules={has_rules})"

    send({"method": "thread/tokenUsage/updated", "params": {"threadId": thread_id, "turnId": turn_id, "tokenUsage": {"last": {"cachedInputTokens": 0, "inputTokens": 1200, "outputTokens": 300, "reasoningOutputTokens": 50, "totalTokens": 1500}, "total": {"cachedInputTokens": 0, "inputTokens": 1200, "outputTokens": 300, "reasoningOutputTokens": 50, "totalTokens": 1500}, "modelContextWindow": 200000}}})
    half = len(reply) // 2
    send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "msg-a", "delta": reply[:half]}})
    send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "msg-a", "delta": reply[half:]}})
    send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "agentMessage", "id": "msg-a", "text": reply, "phase": "final_answer"}}})
    send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed", "items": []}}})
    active_cancel = None

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if rid is None:
        continue

    if method == "initialize":
        send({"id": rid, "result": {"userAgent": "codex-cli/0.130.0-mock"}})
    elif method == "model/list":
        send({"id": rid, "result": {"data": [
            {"model": "gpt-5.5", "displayName": "GPT-5.5", "isDefault": True, "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "medium"}, {"reasoningEffort": "high"}, {"reasoningEffort": "xhigh"}]},
            {"model": "gpt-5.4-mini", "displayName": "GPT-5.4-Mini", "isDefault": False, "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "high"}]},
        ], "nextCursor": None}})
    elif method == "account/read":
        send({"id": rid, "result": {"account": {"type": "chatgpt", "planType": "plus"}, "requiresOpenaiAuth": True}})
    elif method == "account/rateLimits/read":
        send({"id": rid, "result": {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": 1797229318}, "secondary": {"usedPercent": 10, "windowDurationMins": 10080, "resetsAt": 1797671901}, "credits": {"hasCredits": False, "unlimited": False, "balance": "0"}}}})
    elif method == "thread/start":
        recorded_dev_inst = params.get("developerInstructions") or ""
        send({"id": rid, "result": {"thread": {"id": thread_id}}})
    elif method == "thread/resume":
        recorded_dev_inst = params.get("developerInstructions") or ""
        tid = params.get("threadId") or thread_id
        thread_id = tid
        send({"id": rid, "result": {"thread": {"id": tid}}})
    elif method == "turn/start":
        turn_counter += 1
        turn_id = f"turn-{turn_counter}"
        text = ((params.get("input") or [{}])[0]).get("text", "")
        model_name = params.get("model") or "gpt-5.5"
        effort_name = params.get("effort") or ""
        active_cancel = threading.Event()
        send({"id": rid, "result": {"turn": {"id": turn_id, "status": "inProgress"}}})
        threading.Thread(target=run_turn_worker, args=(turn_id, text, model_name, effort_name, active_cancel), daemon=True).start()
    elif method == "turn/steer":
        text = ((params.get("input") or [{}])[0]).get("text", "")
        active_steers.append(text)
        send({"id": rid, "result": {"turnId": params.get("expectedTurnId")}})
    elif method == "turn/interrupt":
        if active_cancel is not None:
            active_cancel.set()
        send({"id": rid, "result": {}})
    elif method == "thread/compact/start":
        send({"id": rid, "result": {}})
        send({"method": "thread/compacted", "params": {"threadId": thread_id, "turnId": "turn-compact"}})
"""


MOCK_SIMPLE_ACP_SCRIPT = r"""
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
                "sessionId": "s-other-1",
                "configOptions": [{"id": "model", "category": "model", "currentValue": "m1", "options": [{"value": "m1", "name": "M1"}]}],
            },
        }), flush=True)
    elif method == "session/prompt":
        sid = (msg.get("params") or {}).get("sessionId", "s-other-1")
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "OTHER_OK"}}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}}), flush=True)
    elif method in ("session/set_mode", "session/close"):
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}), flush=True)
"""


class CodexAppServerTests(unittest.IsolatedAsyncioTestCase):
    def test_command_builder_preserves_existing_mcp_servers_and_env_isolation(self) -> None:
        base_env = {
            "PATH": os.environ.get("PATH", ""),
            "CODEX_APP_RUNTIME_CLI_PATH": r"C:\secret\app.exe",
            "CODEX_APP_TOOLS_PIPE_PATH": r"\\.\pipe\codex",
            "CODEX_WINDOWS_REGISTERED_CORE": "1",
            "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY": "OpenAI.Codex",
        }
        env = build_codex_subprocess_env(proxy_url="none", mcp_token="tok-abc-123", base_env=base_env)
        self.assertEqual(env.get("MOCHIPAW_MCP_TOKEN"), "tok-abc-123")
        self.assertNotIn("CODEX_APP_RUNTIME_CLI_PATH", env)
        self.assertNotIn("CODEX_APP_TOOLS_PIPE_PATH", env)
        self.assertNotIn("CODEX_WINDOWS_REGISTERED_CORE", env)
        self.assertNotIn("CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY", env)
        self.assertIn("127.0.0.1", env.get("NO_PROXY", ""))

        cmd = build_codex_app_server_command(
            [r"C:\Users\demo\AppData\Local\OpenAI\Codex\bin\codex.exe"],
            mcp_url="http://127.0.0.1:8765/mcp",
            mcp_token="tok-abc-123",
            approval_policy="never",
        )
        joined = " ".join(cmd)
        self.assertIn("app-server --listen stdio://", joined)
        self.assertNotIn("mcp_servers={}", joined)
        self.assertIn('mcp_servers.mochipaw.url="http://127.0.0.1:8765/mcp"', cmd)
        self.assertIn("mcp_servers.mochipaw.enabled=true", cmd)
        self.assertIn('mcp_servers.mochipaw.bearer_token_env_var="MOCHIPAW_MCP_TOKEN"', cmd)
        self.assertNotIn("tok-abc-123", joined)

    def test_resolve_codex_binary_windows_and_install_kind(self) -> None:
        self.assertEqual(detect_codex_install_kind(r"C:\Program Files\WindowsApps\OpenAI.Codex_1.0\app\resources\codex.exe"), "msix")
        self.assertEqual(detect_codex_install_kind(r"C:\Users\a\AppData\Local\OpenAI\Codex\bin\codex.exe"), "desktop")
        self.assertEqual(detect_codex_install_kind(r"C:\Users\a\AppData\Roaming\npm\codex.cmd"), "npm")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            desktop_bin = root / "local" / "OpenAI" / "Codex" / "bin"
            desktop_bin.mkdir(parents=True)
            exe = desktop_bin / "codex.exe"
            exe.write_text("stub", encoding="utf-8")

            with mock.patch("shutil.which", return_value=None), mock.patch.dict(
                os.environ, {"LOCALAPPDATA": str(root / "local"), "APPDATA": str(root / "roaming")}, clear=False
            ), mock.patch("mochipaw.bridge.codex_app_server._query_windows_codex_packages", return_value=[]):
                if os.name == "nt":
                    resolved = resolve_codex_binary("codex")
                    self.assertEqual(Path(resolved), exe.resolve())
                    self.assertEqual(resolve_codex_base_command("codex"), [str(exe.resolve())])

    def test_parse_models_and_account_usage_formatting(self) -> None:
        models, efforts, default_m = parse_codex_models_catalog(
            [
                {
                    "model": "gpt-5.5",
                    "displayName": "GPT-5.5",
                    "isDefault": True,
                    "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "xhigh"}],
                },
                {
                    "model": "gpt-5.4-mini",
                    "displayName": "GPT-5.4-Mini",
                    "isDefault": False,
                    "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
                },
            ]
        )
        self.assertEqual(default_m, "gpt-5.5")
        self.assertEqual(models, [("gpt-5.5", "GPT-5.5"), ("gpt-5.4-mini", "GPT-5.4-Mini")])
        self.assertEqual(efforts["gpt-5.5"], [("low", "low"), ("xhigh", "xhigh")])

        usage = parse_codex_account_usage(
            {"account": {"type": "chatgpt", "planType": "plus"}},
            {
                "rateLimits": {
                    "limitId": "codex",
                    "primary": {"usedPercent": 36, "windowDurationMins": 300, "resetsAt": 1797229318},
                    "secondary": {"usedPercent": 22, "windowDurationMins": 10080, "resetsAt": 1797671901},
                    "credits": {"hasCredits": True, "unlimited": False, "balance": "12.50"},
                }
            },
        )
        summary = format_codex_usage_summary(usage, context_usage=(4000, 200000))
        self.assertIn("ChatGPT plus", summary)
        self.assertIn("主窗口 (5小时): 剩余 64%（已用 36%", summary)
        self.assertIn("次窗口 (7天): 剩余 78%（已用 22%", summary)
        self.assertIn("12.50 credits", summary)
        self.assertIn("4,000 / 200,000 tokens（2.0%）", summary)

        signed_out = parse_codex_account_usage({"account": None, "requiresOpenaiAuth": True}, {})
        self.assertEqual(signed_out["status"], "signed-out")
        self.assertIn("codex login", format_codex_usage_summary(signed_out))

    async def test_codex_app_server_end_to_end_with_mcp_models_usage_steer_and_hot_switch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            codex_py = root / "mock_codex_app_server.py"
            codex_py.write_text(MOCK_CODEX_APP_SERVER_SCRIPT, encoding="utf-8")
            acp_py = root / "mock_acp.py"
            acp_py.write_text(MOCK_SIMPLE_ACP_SCRIPT, encoding="utf-8")
            state_file = root / "codex_argv_state.json"

            rules_dir = root / "integrations" / "agy-plugin" / "mochipaw" / "rules"
            rules_dir.mkdir(parents=True)
            (rules_dir / "AGENTS.md").write_text("# MochiPaw 操作守则\n遵守测试规范。", encoding="utf-8")

            personas_dir = root / "personas"
            personas_dir.mkdir(parents=True)
            (personas_dir / "gemini.md").write_text("# 角色设定：测试猫娘\n", encoding="utf-8")

            cfg = AppConfig(
                qq_official=QQOfficialConfig(
                    app_id="APP1",
                    client_secret="SEC1",
                    allowed_openids=["USER_1"],
                    inbound_media_dir=str(root / "in"),
                    outbound_media_dir=str(root / "out"),
                ),
                acp_bridge=AcpBridgeConfig(
                    backend="codex",
                    workdir=str(root),
                    mcp_port=0,
                    mcp_token="secret-mcp-tok",
                    idle_timeout_seconds=-1,
                    prewarm_on_startup=True,
                    sessions_file=str(root / "data" / "acp_sessions.json"),
                    personas={"codex": str(personas_dir / "gemini.md")},
                ),
                arknights=ArknightsConfig(maa_dir=str(root / "maa"), mock_mode=True),
                runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
            )

            with mock.patch.dict(os.environ, {"MOCK_CODEX_STATE_FILE": str(state_file)}, clear=False):
                svc = AcpQQBridgeService(
                    config=cfg,
                    acp_command_overrides={
                        "codex": [sys.executable, str(codex_py)],
                        "agy": [sys.executable, str(acp_py)],
                        "dsh": [sys.executable, str(acp_py)],
                    },
                    repo_dir=root,
                )
                await svc.mcp_server.start()
                svc.acp.set_mcp_endpoint(
                    f"http://127.0.0.1:{svc.mcp_server.bound_port}{cfg.acp_bridge.mcp_path}",
                    cfg.acp_bridge.mcp_token,
                )
                try:
                    # 1. Prewarm starts app-server with dotted MCP overrides (no mcp_servers={}) & rules+persona
                    warmed = await svc.acp.prewarm("USER_1")
                    self.assertTrue(warmed)
                    self.assertTrue(svc.acp.is_process_warm("USER_1"))
                    launch_state = json.loads(state_file.read_text(encoding="utf-8"))
                    self.assertTrue(launch_state["has_token"])
                    self.assertNotIn("mcp_servers={}", " ".join(launch_state["argv"]))

                    # 2. /model lists GPT-5.5 & GPT-5.4-Mini, /model 2 & /effort high switch without restarting process
                    pid_before = svc.acp._processes["USER_1"].proc.pid
                    model_list_txt = await svc._handle_quick_command(OfficialQQMessage(msg_id="m1", user_openid="USER_1", text="/model"))
                    assert model_list_txt is not None
                    self.assertIn("GPT-5.5", model_list_txt)
                    self.assertIn("GPT-5.4-Mini", model_list_txt)

                    sw_model = await svc._handle_quick_command(OfficialQQMessage(msg_id="m2", user_openid="USER_1", text="/model 2"))
                    assert sw_model is not None
                    self.assertIn("gpt-5.4-mini", sw_model)
                    await svc._handle_quick_command(OfficialQQMessage(msg_id="m3", user_openid="USER_1", text="/effort high"))
                    self.assertEqual(svc.acp._processes["USER_1"].proc.pid, pid_before)

                    # 3. Normal turn triggers streaming deltas, MCP screen_capture, tokenUsage, and developerInstructions
                    streamed_chunks: list[str] = []
                    steps: list[str] = []
                    res1 = await svc.acp.ask(
                        "USER_1",
                        "截屏看看",
                        on_step=lambda s: _async_append(steps, str(s.get("tool_name"))),
                        on_text=lambda d, _f: _async_append(streamed_chunks, d),
                    )
                    self.assertTrue(res1.ok)
                    self.assertEqual(res1.conversation_id, "th-codex-001")
                    self.assertIn("gpt-5.4-mini", res1.response)
                    self.assertIn("effort=high", res1.response)
                    self.assertIn("screen_capture", res1.tool_names)
                    self.assertTrue(len(streamed_chunks) >= 2)
                    self.assertIsNotNone(svc.acp.get_context_usage("USER_1"))

                    # 4. /usage queries ChatGPT subscription windows + session tokens
                    usage_txt = await svc._handle_quick_command(OfficialQQMessage(msg_id="m4", user_openid="USER_1", text="/usage"))
                    assert usage_txt is not None
                    self.assertIn("ChatGPT plus", usage_txt)
                    self.assertIn("剩余 75%", usage_txt)
                    self.assertIn("1,500 / 200,000 tokens", usage_txt)

                    # 5. Mid-turn steering via turn/steer
                    t1 = asyncio.create_task(svc.acp.ask("USER_1", "慢一点跑", allow_steer=True))
                    await asyncio.sleep(0.25)
                    t2 = asyncio.create_task(svc.acp.ask("USER_1", "改成直接总结", allow_steer=True))
                    r_first, r_second = await asyncio.gather(t1, t2)
                    self.assertTrue(r_first.superseded)
                    self.assertTrue(r_second.ok)
                    self.assertIn("改成直接总结", r_second.response)

                    # 6. /compact invokes thread/compact/start
                    compact_res = await svc.acp.ask("USER_1", "/compact")
                    self.assertTrue(compact_res.ok)

                    # 7. /stop invokes turn/interrupt cleanly
                    slow_task = asyncio.create_task(svc.acp.ask("USER_1", "慢慢等待中途插话测试", allow_steer=True))
                    await asyncio.sleep(0.25)
                    stop_txt = await svc._handle_quick_command(OfficialQQMessage(msg_id="m5", user_openid="USER_1", text="/stop"))
                    assert stop_txt is not None
                    self.assertIn("已中止", stop_txt)
                    r_stopped = await slow_task
                    self.assertTrue(r_stopped.cancelled)

                    # 8. Hot-switch to AGY and back to Codex resumes persisted thread th-codex-001
                    sw_agy = await svc._handle_quick_command(OfficialQQMessage(msg_id="m6", user_openid="USER_1", text="/backend agy"))
                    assert sw_agy is not None
                    self.assertIn("AGY", sw_agy)
                    sw_back = await svc._handle_quick_command(OfficialQQMessage(msg_id="m7", user_openid="USER_1", text="/backend codex"))
                    assert sw_back is not None
                    self.assertIn("Codex", sw_back)
                    self.assertEqual(svc.acp.get_conversation_id("USER_1"), "th-codex-001")
                    r_resumed = await svc.acp.ask("USER_1", "确认规则注入")
                    self.assertTrue(r_resumed.ok)
                    self.assertIn("rules=True", r_resumed.response)
                finally:
                    await svc.acp.shutdown()
                    await svc.task_manager.shutdown()
                    await svc.mcp_server.stop()

    async def test_codex_progress_aware_timeout_and_compact_session(self) -> None:
        mock_codex_to = r'''
import json, sys, threading, time

events_path = sys.argv[1]
def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

active_turn_id = None
cancel_flag = None

def run_turn(turn_id, text, cflag):
    emit({"method": "turn/started", "params": {"threadId": "th-to-1", "turn": {"id": turn_id, "status": "inProgress"}}})
    if "progress" in text:
        for i in range(4):
            time.sleep(0.15)
            emit({"method": "item/agentMessage/delta", "params": {"threadId": "th-to-1", "turnId": turn_id, "itemId": "m1", "delta": f"c{i} "}})
        emit({"method": "turn/completed", "params": {"threadId": "th-to-1", "turn": {"id": turn_id, "status": "completed"}}})
    elif "stall" in text:
        cflag.wait(timeout=5.0)
        emit({"method": "turn/completed", "params": {"threadId": "th-to-1", "turn": {"id": turn_id, "status": "interrupted"}}})
    else:
        emit({"method": "item/agentMessage/delta", "params": {"threadId": "th-to-1", "turnId": turn_id, "itemId": "m1", "delta": "OK"}})
        emit({"method": "turn/completed", "params": {"threadId": "th-to-1", "turn": {"id": turn_id, "status": "completed"}}})

turn_seq = 0
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        emit({"id": rid, "result": {"userAgent": "codex-test"}})
    elif method == "model/list":
        emit({"id": rid, "result": {"data": [{"id": "gpt-6.3-astra", "model": "gpt-6.3-astra", "displayName": "GPT-6.3", "isDefault": True, "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}]}})
    elif method == "thread/start":
        emit({"id": rid, "result": {"thread": {"id": "th-to-1"}}})
    elif method == "thread/compact/start":
        emit({"id": rid, "result": {}})
        emit({"method": "thread/tokenUsage/updated", "params": {"threadId": "th-to-1", "tokenUsage": {"modelContextWindow": 200000, "last": {"totalTokens": 15000}}}})
        emit({"method": "thread/compacted", "params": {"threadId": "th-to-1"}})
    elif method == "turn/interrupt":
        with open(events_path, "a", encoding="utf-8") as fh:
            fh.write("CODEX_INTERRUPT\n")
        if cancel_flag is not None:
            cancel_flag.set()
        emit({"id": rid, "result": {}})
    elif method == "turn/start":
        turn_seq += 1
        tid = f"turn-{turn_seq}"
        txt = (params.get("input") or [{}])[0].get("text", "")
        active_turn_id = tid
        cancel_flag = threading.Event()
        emit({"id": rid, "result": {"turn": {"id": tid, "status": "inProgress"}}})
        threading.Thread(target=run_turn, args=(tid, txt, cancel_flag), daemon=True).start()
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "mock_codex_to.py"
            events_file = root / "codex_events.txt"
            script.write_text(mock_codex_to, encoding="utf-8")
            cfg = AcpBridgeConfig(
                backend="codex",
                workdir=str(root),
                idle_timeout_seconds=-1,
                prewarm_on_startup=False,
                turn_timeout_seconds=0.35,
                turn_max_wall_seconds=5.0,
                sessions_file=str(root / "data" / "acp_sessions.json"),
            )
            runner = AcpRunner(cfg, command_overrides_by_backend={"codex": [sys.executable, str(script), str(events_file)]})
            try:
                r_prog = await runner.ask("U_CX", "progress")
                self.assertTrue(r_prog.ok)
                self.assertIn("c3", r_prog.response)

                with self.assertRaises(asyncio.TimeoutError) as ctx:
                    await runner.ask("U_CX", "stall")
                self.assertIn("空闲超时", str(ctx.exception))
                self.assertIn("CODEX_INTERRUPT", events_file.read_text(encoding="utf-8"))

                comp = await runner.compact_session("U_CX")
                self.assertTrue(comp["ok"])
                self.assertEqual(comp["after"], (15000, 200000))
            finally:
                await runner.shutdown()

    async def test_codex_commentary_websearch_and_final_answer_do_not_duplicate_in_c2c_stream(self) -> None:
        from mochipaw.bot.qq_stream import C2CStreamSession

        mock_codex_commentary = r'''
import json, sys, threading, time

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=True) + "\n")
    sys.stdout.flush()

def run_turn(turn_id, text):
    emit({"method": "turn/started", "params": {"threadId": "th-cm-1", "turn": {"id": turn_id, "status": "inProgress"}}})
    if "partial" in text:
        emit({"method": "item/started", "params": {"threadId": "th-cm-1", "turnId": turn_id, "item": {"type": "agentMessage", "id": "m-1", "phase": "partial_answer"}}})
        emit({"method": "item/agentMessage/delta", "params": {"threadId": "th-cm-1", "turnId": turn_id, "itemId": "m-1", "delta": "第一条。"}})
        emit({"method": "item/completed", "params": {"threadId": "th-cm-1", "turnId": turn_id, "item": {"type": "agentMessage", "id": "m-1", "text": "第一条。", "phase": "partial_answer"}}})
        emit({"method": "item/started", "params": {"threadId": "th-cm-1", "turnId": turn_id, "item": {"type": "agentMessage", "id": "m-2", "phase": "final_answer"}}})
        emit({"method": "item/agentMessage/delta", "params": {"threadId": "th-cm-1", "turnId": turn_id, "itemId": "m-2", "delta": "第二条。"}})
        emit({"method": "item/completed", "params": {"threadId": "th-cm-1", "turnId": turn_id, "item": {"type": "agentMessage", "id": "m-2", "text": "第二条。", "phase": "final_answer"}}})
    elif "only-commentary" in text:
        emit({"method": "item/started", "params": {"threadId": "th-cm-1", "turnId": turn_id, "item": {"type": "agentMessage", "id": "oc-1", "phase": "commentary"}}})
        emit({"method": "item/agentMessage/delta", "params": {"threadId": "th-cm-1", "turnId": turn_id, "itemId": "oc-1", "delta": "仅有的补充说明。"}})
        emit({"method": "item/completed", "params": {"threadId": "th-cm-1", "turnId": turn_id, "item": {"type": "agentMessage", "id": "oc-1", "text": "仅有的补充说明。", "phase": "commentary"}}})
    else:
        emit({"method": "item/started", "params": {"threadId": "th-cm-1", "turnId": turn_id, "item": {"type": "agentMessage", "id": "c-1", "phase": "commentary"}}})
        emit({"method": "item/agentMessage/delta", "params": {"threadId": "th-cm-1", "turnId": turn_id, "itemId": "c-1", "delta": "我查一下。"}})
        emit({"method": "item/completed", "params": {"threadId": "th-cm-1", "turnId": turn_id, "item": {"type": "agentMessage", "id": "c-1", "text": "我查一下。", "phase": "commentary"}}})
        emit({"method": "item/started", "params": {"threadId": "th-cm-1", "turnId": turn_id, "item": {"type": "webSearch", "id": "ws-1", "query": "test"}}})
        time.sleep(0.05)
        emit({"method": "item/completed", "params": {"threadId": "th-cm-1", "turnId": turn_id, "item": {"type": "webSearch", "id": "ws-1", "query": "test"}}})
        emit({"method": "item/started", "params": {"threadId": "th-cm-1", "turnId": turn_id, "item": {"type": "agentMessage", "id": "f-1", "phase": "final_answer"}}})
        emit({"method": "item/agentMessage/delta", "params": {"threadId": "th-cm-1", "turnId": turn_id, "itemId": "f-1", "delta": "最终结论"}})
        emit({"method": "item/agentMessage/delta", "params": {"threadId": "th-cm-1", "turnId": turn_id, "itemId": "f-1", "delta": "在这里。"}})
        emit({"method": "item/completed", "params": {"threadId": "th-cm-1", "turnId": turn_id, "item": {"type": "agentMessage", "id": "f-1", "text": "最终结论在这里。", "phase": "final_answer"}}})
    emit({"method": "turn/completed", "params": {"threadId": "th-cm-1", "turn": {"id": turn_id, "status": "completed"}}})

seq = 0
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        emit({"id": rid, "result": {"userAgent": "codex-test"}})
    elif method == "model/list":
        emit({"id": rid, "result": {"data": [{"model": "gpt-5.5", "displayName": "GPT-5.5", "isDefault": True}]}})
    elif method == "thread/start":
        emit({"id": rid, "result": {"thread": {"id": "th-cm-1"}}})
    elif method == "turn/start":
        seq += 1
        tid = f"turn-{seq}"
        txt = ((params.get("input") or [{}])[0]).get("text", "")
        emit({"id": rid, "result": {"turn": {"id": tid, "status": "inProgress"}}})
        threading.Thread(target=run_turn, args=(tid, txt), daemon=True).start()
'''

        class _StubQQClient:
            def __init__(self) -> None:
                self.frames: list[dict[str, object]] = []
                self._stream_messages_supported: bool | None = None
                self._seq = 0

            def _next_msg_seq(self, _msg_id: str) -> int:
                self._seq += 1
                return self._seq

            async def _post_api(self, _path: str, req: dict[str, object]) -> dict[str, object]:
                self.frames.append(dict(req))
                return {"id": "sm_1"}

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "mock_codex_commentary.py"
            script.write_text(mock_codex_commentary, encoding="utf-8")
            cfg = AcpBridgeConfig(
                backend="codex",
                workdir=str(root),
                idle_timeout_seconds=-1,
                prewarm_on_startup=False,
                sessions_file=str(root / "data" / "acp_sessions.json"),
            )
            runner = AcpRunner(cfg, command_overrides_by_backend={"codex": [sys.executable, str(script)]})
            try:
                # 1. Streaming C2C: commentary is suppressed; only final_answer streams once
                client = _StubQQClient()
                stream = C2CStreamSession(client, "U_CM", msg_id="m_1", throttle_ms=300)  # type: ignore[arg-type]
                steps: list[str] = []

                async def _on_text(_delta: str, full: str) -> None:
                    await stream.update(full)

                res_stream = await runner.ask(
                    "U_CM",
                    "查一下",
                    on_step=lambda s: _async_append(steps, str(s.get("tool_name"))),
                    on_text=_on_text,
                )
                await asyncio.sleep(0)
                delivered = await stream.complete(res_stream.response)
                self.assertTrue(delivered)
                self.assertIn("web_search", steps)
                self.assertEqual(res_stream.response, "最终结论在这里。")
                for fr in client.frames:
                    self.assertNotIn("我查一下", str(fr["content_raw"]))
                done_frames = [f for f in client.frames if f["input_state"] == 10]
                self.assertEqual(len(done_frames), 1)
                self.assertEqual(done_frames[0]["content_raw"], "最终结论在这里。")
                self.assertEqual(str(done_frames[0]["content_raw"]).count("最终结论在这里。"), 1)

                # 2. Non-streaming (e.g. group chat): also returns strictly final_answer
                res_plain = await runner.ask("U_CM", "查一下")
                self.assertEqual(res_plain.response, "最终结论在这里。")

                # 3. Commentary-only completed turn: suppressed during stream, safely returned as fallback
                seen_oc: list[str] = []
                res_oc = await runner.ask("U_CM", "only-commentary", on_text=lambda d, _f: _async_append(seen_oc, d))
                await asyncio.sleep(0)
                self.assertEqual(seen_oc, [])
                self.assertEqual(res_oc.response, "仅有的补充说明。")

                # 4. partial_answer + final_answer without tool: separated with \n\n and never duplicated
                client_pt = _StubQQClient()
                stream_pt = C2CStreamSession(client_pt, "U_CM", msg_id="m_2", throttle_ms=300)  # type: ignore[arg-type]

                async def _on_text_pt(_delta: str, full: str) -> None:
                    await stream_pt.update(full)

                res_pt = await runner.ask("U_CM", "partial", on_text=_on_text_pt)
                await asyncio.sleep(0)
                await stream_pt.complete(res_pt.response)
                self.assertEqual(client_pt.frames[-1]["content_raw"], "第一条。\n\n第二条。")

                # 5. C2CStreamSession defense-in-depth when caller passes only the final suffix
                client_def = _StubQQClient()
                stream_def = C2CStreamSession(client_def, "U_CM", msg_id="m_3", throttle_ms=5000)  # type: ignore[arg-type]
                await stream_def.update("我查下。\n\n我查完了。")
                await stream_def.complete("我查完了。")
                self.assertEqual(client_def.frames[-1]["content_raw"], "我查下。\n\n我查完了。")

                client_buf = _StubQQClient()
                stream_buf = C2CStreamSession(client_buf, "U_CM", msg_id="m_4", throttle_ms=5000)  # type: ignore[arg-type]
                await stream_buf.update("我查下。")
                await stream_buf.update("我查下。\n\n最终答案")
                await stream_buf.complete("最终答案")
                self.assertEqual(client_buf.frames[-1]["content_raw"], "我查下。\n\n最终答案")

                client_norm = _StubQQClient()
                stream_norm = C2CStreamSession(client_norm, "U_CM", msg_id="m_5", throttle_ms=5000)  # type: ignore[arg-type]
                await stream_norm.update("你好")
                await stream_norm.complete("你好世界")
                self.assertEqual(client_norm.frames[-1]["content_raw"], "你好世界")
            finally:
                await runner.shutdown()


async def _async_append(target: list[str], value: str) -> None:
    target.append(value)


if __name__ == "__main__":
    unittest.main()
