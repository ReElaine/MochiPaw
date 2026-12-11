from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mochipaw.bot.qq_official import (
    QQ_MD5_10M_BYTES,
    OutboundFileError,
    QQOfficialBotClient,
    resolve_outbound_file,
)
from mochipaw.bridge.service import AcpQQBridgeService
from mochipaw.config import (
    AcpBridgeConfig,
    AppConfig,
    ArknightsConfig,
    QQOfficialConfig,
    RuntimeConfig,
)
from mochipaw.core.types import SessionContext


class _MockQQUploadServer:
    """Minimal QQ OpenAPI v2 stand-in for token, chunked upload, direct upload, and C2C messages."""

    def __init__(self, *, block_size: int = 5 * 1024 * 1024, prepare_failures: list[tuple[int, str]] | None = None) -> None:
        self.block_size = block_size
        self.prepare_failures = list(prepare_failures or [])
        self.calls: list[tuple[str, str, Any]] = []
        self.parts_data: dict[int, bytes] = {}
        self.part_finish: list[dict[str, Any]] = []
        self.prepare_payloads: list[dict[str, Any]] = []
        self.files_payloads: list[dict[str, Any]] = []
        self.messages: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self.port = 0

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _read_body(self) -> bytes:
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length else b""

            def _json(self, status: int, obj: Any) -> None:
                body = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_PUT(self) -> None:
                data = self._read_body()
                outer.calls.append(("PUT", self.path, len(data)))
                if self.headers.get("Authorization"):
                    self._json(400, {"error": "presigned PUT must not carry bot token"})
                    return
                idx = int(self.path.rsplit("/", 1)[-1])
                outer.parts_data[idx] = data
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:
                raw = self._read_body()
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                outer.calls.append(("POST", self.path, payload))
                if self.path == "/app/getAppAccessToken":
                    self._json(200, {"access_token": "TOKEN_X", "expires_in": 7200})
                    return
                if self.path.endswith("/upload_prepare"):
                    outer.prepare_payloads.append(payload)
                    if outer.prepare_failures:
                        status, body = outer.prepare_failures.pop(0)
                        self._json(status, {"message": body, "code": body})
                        return
                    size = int(payload["file_size"])
                    parts = []
                    idx = 0
                    offset = 0
                    while offset < size:
                        length = min(outer.block_size, size - offset)
                        parts.append(
                            {
                                "index": idx,
                                "presigned_url": f"{outer.base}/cos/part/{idx}",
                                "block_size": str(length),
                            }
                        )
                        offset += length
                        idx += 1
                    # Deliberately shuffle order to verify client sorts by index
                    parts = list(reversed(parts))
                    self._json(
                        200,
                        {
                            "upload_id": "UP-123",
                            "block_size": str(outer.block_size),
                            "parts": parts,
                            "upload_config": {"concurrency": 1, "retry_timeout": 300, "retry_delay": 1},
                        },
                    )
                    return
                if self.path.endswith("/upload_part_finish"):
                    outer.part_finish.append(payload)
                    self._json(200, {})
                    return
                if self.path.endswith("/files"):
                    outer.files_payloads.append(payload)
                    self._json(200, {"file_info": "FILE_INFO_ABC", "file_uuid": "u1", "ttl": 0})
                    return
                if self.path.endswith("/messages"):
                    outer.messages.append(payload)
                    self._json(200, {"id": f"msg-{len(outer.messages)}"})
                    return
                self._json(404, {"message": "not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_port
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


async def _noop_handler(_msg: Any) -> None:
    return None


class QQOutboundFileTests(unittest.IsolatedAsyncioTestCase):
    def test_resolve_outbound_file_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allowed = root / "data"
            outbox = allowed / "qq_outbox"
            outbox.mkdir(parents=True)
            outside = root / "outside"
            outside.mkdir()

            ok_file = outbox / "report.pdf"
            ok_file.write_bytes(b"%PDF-1.7 hello")
            self.assertEqual(resolve_outbound_file(str(ok_file), [allowed]), ok_file.resolve())

            # Outside allowed roots
            out_file = outside / "notes.md"
            out_file.write_text("x", encoding="utf-8")
            with self.assertRaises(OutboundFileError):
                resolve_outbound_file(str(out_file), [allowed])

            # `..` traversal that resolves outside roots
            with self.assertRaises(OutboundFileError):
                resolve_outbound_file(str(allowed / ".." / "outside" / "notes.md"), [allowed])

            # Sensitive files are blocked even inside allowed roots
            for name in (".env", ".env.local", "config.yaml", "id_ed25519", "server.pem", "my_credentials.json", "acp_sessions.json"):
                p = allowed / name
                p.write_text("secret", encoding="utf-8")
                with self.assertRaises(OutboundFileError, msg=name):
                    resolve_outbound_file(str(p), [allowed])
            ssh_dir = allowed / ".ssh"
            ssh_dir.mkdir()
            (ssh_dir / "notes.txt").write_text("k", encoding="utf-8")
            with self.assertRaises(OutboundFileError):
                resolve_outbound_file(str(ssh_dir / "notes.txt"), [allowed])

            # Missing / empty / oversized
            with self.assertRaises(OutboundFileError):
                resolve_outbound_file(str(outbox / "missing.pdf"), [allowed])
            empty = outbox / "empty.txt"
            empty.write_bytes(b"")
            with self.assertRaises(OutboundFileError):
                resolve_outbound_file(str(empty), [allowed])
            big = outbox / "big.zip"
            big.write_bytes(b"0" * 4096)
            with self.assertRaises(OutboundFileError):
                resolve_outbound_file(str(big), [allowed], max_bytes=2048)

            # No roots configured
            with self.assertRaises(OutboundFileError):
                resolve_outbound_file(str(ok_file), [])

    async def test_chunked_upload_large_file_and_send(self) -> None:
        server = _MockQQUploadServer(block_size=5 * 1024 * 1024, prepare_failures=[(500, "40093001 try again")])
        server.start()
        try:
            cfg = QQOfficialConfig(
                app_id="APP",
                client_secret="SEC",
                api_base_url=server.base,
                token_url=f"{server.base}/app/getAppAccessToken",
            )
            client = QQOfficialBotClient(config=cfg, on_message=_noop_handler)
            client._upload_retry_delay = 0.01
            data = os.urandom(12 * 1024 * 1024 + 123)  # 3 parts: 5MB + 5MB + ~2MB
            try:
                await client.send_c2c_file("OPENID_1", data, "练习册.pdf", caption="这是本周练习册")
            finally:
                await client.close()

            # prepare retried once after retryable 40093001, with correct digests
            self.assertEqual(len(server.prepare_payloads), 2)
            prep = server.prepare_payloads[-1]
            self.assertEqual(prep["file_type"], 4)
            self.assertEqual(prep["file_name"], "练习册.pdf")
            self.assertEqual(prep["file_size"], str(len(data)))
            self.assertEqual(prep["md5"], hashlib.md5(data).hexdigest())
            self.assertEqual(prep["sha1"], hashlib.sha1(data).hexdigest())
            self.assertEqual(prep["md5_10m"], hashlib.md5(data[:QQ_MD5_10M_BYTES]).hexdigest())

            # parts reassemble exactly, finished in index order with per-part md5
            self.assertEqual(sorted(server.parts_data), [0, 1, 2])
            self.assertEqual(b"".join(server.parts_data[i] for i in range(3)), data)
            self.assertEqual([p["part_index"] for p in server.part_finish], [0, 1, 2])
            for p in server.part_finish:
                self.assertEqual(p["upload_id"], "UP-123")
                self.assertEqual(p["md5"], hashlib.md5(server.parts_data[p["part_index"]]).hexdigest())

            # merge then send msg_type=7 file card + caption text
            self.assertEqual(
                server.files_payloads,
                [{"upload_id": "UP-123", "file_type": 4, "file_name": "练习册.pdf", "srv_send_msg": False}],
            )
            self.assertEqual(server.messages[0]["msg_type"], 7)
            self.assertEqual(server.messages[0]["media"], {"file_info": "FILE_INFO_ABC"})
            self.assertEqual(server.messages[1]["content"], "这是本周练习册")
        finally:
            server.stop()

    async def test_small_file_falls_back_to_direct_upload_when_prepare_rejected(self) -> None:
        server = _MockQQUploadServer(prepare_failures=[(404, "not found")])
        server.start()
        try:
            cfg = QQOfficialConfig(
                app_id="APP",
                client_secret="SEC",
                api_base_url=server.base,
                token_url=f"{server.base}/app/getAppAccessToken",
            )
            client = QQOfficialBotClient(config=cfg, on_message=_noop_handler)
            client._upload_retry_delay = 0.01
            data = b"# Notes\n\nhello world\n"
            try:
                await client.send_c2c_file("OPENID_2", data, "notes.md")
            finally:
                await client.close()

            self.assertEqual(len(server.prepare_payloads), 1)  # 404 is not retried
            self.assertEqual(server.parts_data, {})
            self.assertEqual(len(server.files_payloads), 1)
            direct = server.files_payloads[0]
            self.assertEqual(direct["file_type"], 4)
            self.assertEqual(direct["file_name"], "notes.md")
            self.assertEqual(base64.b64decode(direct["file_data"]), data)
            self.assertEqual(server.messages[0]["media"], {"file_info": "FILE_INFO_ABC"})
            self.assertEqual(len(server.messages), 1)
        finally:
            server.stop()

    async def test_qq_send_file_tool_validation_and_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            cfg = AppConfig(
                qq_official=QQOfficialConfig(
                    app_id="APP",
                    client_secret="SEC",
                    allowed_openids=["OPENID_T"],
                    inbound_media_dir=str(data_dir / "qq_inbound"),
                    outbound_media_dir=str(data_dir / "qq_outbox"),
                    outbound_max_file_bytes=1024 * 1024,
                ),
                acp_bridge=AcpBridgeConfig(
                    workdir=str(root),
                    mcp_port=0,
                    prewarm_on_startup=False,
                    sessions_file=str(data_dir / "acp_sessions.json"),
                ),
                arknights=ArknightsConfig(maa_dir=str(root / "maa"), mock_mode=True),
                runtime=RuntimeConfig(data_dir=str(data_dir), screenshot_dir=str(data_dir / "shots")),
            )
            svc = AcpQQBridgeService(config=cfg, repo_dir=root)
            self.assertIn("qq_send_file", svc.registry.list_tool_names())
            self.assertTrue((data_dir / "qq_outbox").is_dir())

            sent: list[dict[str, Any]] = []

            async def _fake_send(openid: str, path: Path, filename: str = "", caption: str = "", reply_msg_id: Any = None) -> dict[str, Any]:
                sent.append({"openid": openid, "path": Path(path), "filename": filename, "caption": caption})
                return {"id": "m1"}

            svc.qq.send_c2c_local_file = _fake_send  # type: ignore[method-assign]
            ctx = SessionContext(session_id="mcp:acp-qq")

            report = data_dir / "qq_outbox" / "weekly.pdf"
            report.write_bytes(b"%PDF-1.7 weekly")
            res = await svc._tool_qq_send_file({"file_path": str(report), "filename": "周报", "caption": "请查收"}, ctx)
            self.assertFalse(res.is_error, res.output)
            self.assertEqual(sent[-1]["openid"], "OPENID_T")
            self.assertEqual(sent[-1]["filename"], "周报.pdf")
            self.assertEqual(sent[-1]["caption"], "请查收")
            self.assertTrue(svc._turn_explicit_image_sent)

            secret = data_dir / ".env"
            secret.write_text("QQ_BOT_CLIENT_SECRET=xxx", encoding="utf-8")
            res_secret = await svc._tool_qq_send_file({"file_path": str(secret)}, ctx)
            self.assertTrue(res_secret.is_error)
            self.assertIn("敏感", res_secret.output["error"])

            outside = root / "elsewhere.txt"
            outside.write_text("hi", encoding="utf-8")
            res_out = await svc._tool_qq_send_file({"file_path": str(outside)}, ctx)
            self.assertTrue(res_out.is_error)
            self.assertIn("不在允许外发的目录", res_out.output["error"])

            huge = data_dir / "qq_outbox" / "huge.zip"
            huge.write_bytes(b"0" * (2 * 1024 * 1024))
            res_big = await svc._tool_qq_send_file({"file_path": str(huge)}, ctx)
            self.assertTrue(res_big.is_error)
            self.assertIn("过大", res_big.output["error"])
            self.assertEqual(len(sent), 1)

            await svc.qq.close()


if __name__ == "__main__":
    unittest.main()
