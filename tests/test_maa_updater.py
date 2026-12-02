from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import httpx

from autoarkknights.games.arknights.maa_updater import MaaUpdater, parse_maa_version


def _make_zip_bytes(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(name, data)
    return buf.getvalue()


class MaaUpdaterTests(unittest.IsolatedAsyncioTestCase):
    async def test_version_parsing_and_resource_hot_update_preserves_config(self) -> None:
        self.assertGreater(parse_maa_version("v6.23.2"), parse_maa_version("v6.23.2-beta.1"))
        self.assertGreater(parse_maa_version("v6.24.0"), parse_maa_version("v6.23.9"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            maa_dir = root / "MAA"
            (maa_dir / "resource").mkdir(parents=True)
            (maa_dir / "config").mkdir(parents=True)
            (maa_dir / ".maa_binary_version").write_text("v6.23.2", encoding="utf-8")
            (maa_dir / "config" / "gui.new.json").write_text('{"keep": "user_setting"}', encoding="utf-8")
            (maa_dir / "resource" / "version.json").write_text(
                json.dumps({"activity": {"name": "雪山降临1101"}, "last_updated": "2026-11-24 02:54:06.000"}, ensure_ascii=False),
                encoding="utf-8",
            )

            new_res_ver = json.dumps(
                {
                    "activity": {"name": "星星不愿入睡"},
                    "gacha": {"pool": "惊奇幻想夜"},
                    "last_updated": "2026-12-02 05:32:04.000",
                },
                ensure_ascii=False,
            )
            res_zip = _make_zip_bytes(
                {
                    "MaaResource-main/resource/version.json": new_res_ver,
                    "MaaResource-main/resource/tasks.json": '{"act56side": true}',
                }
            )

            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path.endswith("/releases/latest"):
                    return httpx.Response(
                        200,
                        json={
                            "tag_name": "v6.23.2",
                            "prerelease": False,
                            "published_at": "2026-11-25T20:34:24Z",
                            "assets": [
                                {"name": "MAA-v6.23.2-win-x64.zip", "browser_download_url": "https://example.test/maa-6.23.2.zip"}
                            ],
                        },
                    )
                if request.url.path.endswith("/version.json"):
                    return httpx.Response(200, text=new_res_ver)
                if request.url.path.endswith("/main.zip"):
                    return httpx.Response(200, content=res_zip)
                return httpx.Response(404)

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                updater = MaaUpdater(
                    maa_dir=maa_dir,
                    update_cache_dir=root / "updates",
                    releases_api_url="https://example.test/releases",
                    resource_version_url="https://example.test/resource/version.json",
                    resource_zip_url="https://example.test/main.zip",
                    http_client=http_client,
                    mock_mode=True,
                )

                chk = await updater.check_updates()
                self.assertFalse(chk["binary_update_available"])
                self.assertTrue(chk["resource_update_available"])
                self.assertEqual(chk["remote_resource"]["activity"], "星星不愿入睡")

                res = await updater.update(target="auto")
                self.assertTrue(res["updated"])
                self.assertEqual(res["mode"], "resource")
                self.assertEqual(res["after"]["activity"], "星星不愿入睡")
                self.assertTrue((maa_dir / "resource" / "version.json.bak").is_file())
                self.assertEqual((maa_dir / "resource" / "tasks.json").read_text(encoding="utf-8"), '{"act56side": true}')
                # User config untouched!
                self.assertEqual((maa_dir / "config" / "gui.new.json").read_text(encoding="utf-8"), '{"keep": "user_setting"}')

                # Second auto update sees everything up-to-date
                res2 = await updater.update(target="auto")
                self.assertFalse(res2["updated"])

    async def test_full_update_preserves_config_and_stages_when_dll_locked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            maa_dir = root / "MAA"
            (maa_dir / "resource").mkdir(parents=True)
            (maa_dir / "config").mkdir(parents=True)
            (maa_dir / "adb").mkdir(parents=True)
            (maa_dir / ".maa_binary_version").write_text("v6.23.2", encoding="utf-8")
            (maa_dir / "MaaCore.dll").write_bytes(b"OLD_DLL")
            (maa_dir / "config" / "gui.new.json").write_text('{"secret": "preserve"}', encoding="utf-8")
            (maa_dir / "adb" / "adb.exe").write_bytes(b"EXISTING_ADB")

            v624_res_ver = json.dumps({"activity": {"name": "星星不愿入睡"}, "last_updated": "2026-12-02 05:32:04.000"}, ensure_ascii=False)
            full_zip = _make_zip_bytes(
                {
                    "MaaCore.dll": b"NEW_DLL_624",
                    "MAA.exe": b"NEW_EXE_624",
                    "config/gui.new.json": '{"overwrite": "BAD"}',
                    "adb/adb.exe": b"OVERWRITE_BAD_ADB",
                    "resource/version.json": v624_res_ver,
                }
            )

            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path.endswith("/releases/latest"):
                    return httpx.Response(
                        200,
                        json={
                            "tag_name": "v6.24.0",
                            "prerelease": False,
                            "published_at": "2026-12-03T00:00:00Z",
                            "assets": [
                                {"name": "MAA-v6.24.0-win-x64.zip", "browser_download_url": "https://example.test/MAA-v6.24.0-win-x64.zip"}
                            ],
                        },
                    )
                if request.url.path.endswith("/version.json"):
                    return httpx.Response(200, text=v624_res_ver)
                if request.url.path.endswith("MAA-v6.24.0-win-x64.zip"):
                    return httpx.Response(200, content=full_zip)
                return httpx.Response(404)

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                updater = MaaUpdater(
                    maa_dir=maa_dir,
                    update_cache_dir=root / "updates",
                    releases_api_url="https://example.test/releases",
                    resource_version_url="https://example.test/resource/version.json",
                    resource_zip_url="https://example.test/main.zip",
                    http_client=http_client,
                    mock_mode=False,
                )

                # Simulate MaaCore.dll locked in-process: resource updates immediately, binary stages for startup!
                with mock.patch("autoarkknights.games.arknights.maa_updater.is_windows_process_running", return_value=False), \
                     mock.patch("autoarkknights.games.arknights.maa_updater.is_file_locked", return_value=True):
                    res_staged = await updater.update(target="auto")
                    self.assertTrue(res_staged["updated"])
                    self.assertTrue(res_staged["binary_staged_for_restart"])
                    self.assertEqual((maa_dir / "MaaCore.dll").read_bytes(), b"OLD_DLL")
                    self.assertIn("星星不愿入睡", (maa_dir / "resource" / "version.json").read_text(encoding="utf-8"))

                # Simulate next startup (DLL unlocked): pending update applies cleanly while preserving config/ and adb/!
                with mock.patch("autoarkknights.games.arknights.maa_updater.is_windows_process_running", return_value=False), \
                     mock.patch("autoarkknights.games.arknights.maa_updater.is_file_locked", return_value=False):
                    applied = updater.apply_pending_full_update()
                    self.assertIsNotNone(applied)
                    self.assertTrue(applied["applied"])
                    self.assertEqual((maa_dir / "MaaCore.dll").read_bytes(), b"NEW_DLL_624")
                    self.assertEqual((maa_dir / "config" / "gui.new.json").read_text(encoding="utf-8"), '{"secret": "preserve"}')
                    self.assertEqual((maa_dir / "adb" / "adb.exe").read_bytes(), b"EXISTING_ADB")

    async def test_binary_alias_reuses_staged_zip_without_redownload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            maa_dir = root / "MAA"
            (maa_dir / "resource").mkdir(parents=True)
            (maa_dir / "config").mkdir(parents=True)
            (maa_dir / "MaaCore.dll").write_bytes(b"OLD_DLL")
            (maa_dir / "config" / "gui.new.json").write_text('{"keep": true}', encoding="utf-8")
            v624_res_ver = json.dumps({"last_updated": "2026-12-02 10:00:00", "activity": {"name": "星星不愿入睡"}})
            (maa_dir / "resource" / "version.json").write_text(v624_res_ver, encoding="utf-8")

            full_zip = _make_zip_bytes({
                "MAA.exe": b"NEW_EXE_624",
                "MaaCore.dll": b"NEW_DLL_624",
                "resource/version.json": v624_res_ver.encode("utf-8"),
            })
            dl_calls = 0

            def handler(request: httpx.Request) -> httpx.Response:
                nonlocal dl_calls
                if request.url.path.endswith("/releases/latest"):
                    return httpx.Response(200, json={
                        "tag_name": "v6.24.0",
                        "assets": [{"name": "MAA-v6.24.0-win-x64.zip", "browser_download_url": "https://example.test/MAA-v6.24.0-win-x64.zip"}],
                    })
                if request.url.path.endswith("/version.json"):
                    return httpx.Response(200, text=v624_res_ver)
                if request.url.path.endswith("MAA-v6.24.0-win-x64.zip"):
                    dl_calls += 1
                    return httpx.Response(200, content=full_zip)
                return httpx.Response(404)

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                updater = MaaUpdater(
                    maa_dir=maa_dir,
                    update_cache_dir=root / "updates",
                    releases_api_url="https://example.test/releases",
                    resource_version_url="https://example.test/resource/version.json",
                    resource_zip_url="https://example.test/main.zip",
                    http_client=http_client,
                    mock_mode=False,
                )
                with mock.patch("autoarkknights.games.arknights.maa_updater.is_windows_process_running", return_value=False), \
                     mock.patch("autoarkknights.games.arknights.maa_updater.is_file_locked", return_value=True):
                    res1 = await updater.update(target="binary")
                    self.assertTrue(res1["binary_staged_for_restart"])
                    self.assertEqual(dl_calls, 1)

                # Once worker exits and DLL unlocks, calling target="binary" applies staged zip directly with 0 redownload!
                with mock.patch("autoarkknights.games.arknights.maa_updater.is_windows_process_running", return_value=False), \
                     mock.patch("autoarkknights.games.arknights.maa_updater.is_file_locked", return_value=False):
                    res2 = await updater.update(target="binary")
                    self.assertTrue(res2["updated"])
                    self.assertEqual(res2["mode"], "full_from_staged")
                    self.assertEqual(res2["downloaded_bytes"], 0)
                    self.assertEqual(dl_calls, 1)
                    self.assertEqual((maa_dir / "MaaCore.dll").read_bytes(), b"NEW_DLL_624")
                    self.assertEqual((maa_dir / "config" / "gui.new.json").read_text(encoding="utf-8"), '{"keep": true}')

    async def test_maacore_isolated_worker_subprocess_events_and_cancel(self) -> None:
        import asyncio
        from autoarkknights.games.arknights.maacore import MaaCoreEngine

        with tempfile.TemporaryDirectory() as td:
            engine = MaaCoreEngine(
                maa_dir=td,
                adb_path="adb.exe",
                adb_address="127.0.0.1:16384",
                guard_maa_gui_process=False,
                mock_mode=False,
                isolate_process=True,
            )
            seen_events: list[int] = []

            async def _on_evt(evt) -> None:
                seen_events.append(evt.msg_id)

            # 1. End-to-end subprocess worker run streaming events and cleaning up worker process
            summary = await engine._run_in_worker(
                [("StartUp", {}), ("Fight", {"stage": "DS-8"})],
                on_event=_on_evt,
                worker_mock_mode=True,
            )
            self.assertTrue(summary.ok)
            self.assertFalse(summary.stopped)
            self.assertEqual(summary.completed_chains, ["StartUp", "Fight"])
            self.assertIn(3, seen_events)
            self.assertIsNone(engine._active_worker)

            # 2. Mid-run cancel sends stop over stdin and cleanly terminates worker
            cancel_ev = asyncio.Event()

            async def _trigger_cancel() -> None:
                await asyncio.sleep(0.1)
                cancel_ev.set()

            t_cancel = asyncio.create_task(_trigger_cancel())
            try:
                summary2 = await engine._run_in_worker(
                    [("StartUp", {}), ("Recruit", {}), ("Infrast", {}), ("Fight", {})],
                    cancel_event=cancel_ev,
                    worker_mock_mode=True,
                )
            finally:
                await t_cancel
            self.assertTrue(summary2.stopped)
            self.assertFalse(summary2.ok)
            self.assertIsNone(engine._active_worker)


if __name__ == "__main__":
    unittest.main()
