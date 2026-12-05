from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from mochipaw.config import AppConfig
from mochipaw.core.registry import ToolRegistry
from mochipaw.core.task_manager import TaskManager, TaskStatus
from mochipaw.core.types import SessionContext
from mochipaw.games.arknights.maa_config import MaaConfigManager
from mochipaw.games.arknights.maa_logs import MaaLogReader
from mochipaw.games.arknights.maacore import _load_maa_resources_native
from mochipaw.games.arknights.plugin import ArknightsPlugin


SAMPLE_GUI_NEW_JSON = {
    "Current": "Default",
    "Timers": {
        "List": [
            {"Id": 0, "IsEnabled": False, "Config": "Default", "Hour": 6, "Minute": 0},
            {"Id": 1, "IsEnabled": True, "Config": "Default", "Hour": 18, "Minute": 0},
        ]
    },
    "Configurations": {
        "Default": {
            "TaskQueue": [
                {"TaskType": "StartUp", "Name": "开始唤醒", "IsEnable": False, "AccountSwitchEnabled": False},
                {"TaskType": "Recruit", "Name": "自动公招", "IsEnable": False, "MaxTimes": 20, "RefreshLevel3": True},
                {"TaskType": "Infrast", "Name": "基建换班", "IsEnable": False, "Mode": "Normal", "DormThreshold": 30},
                {"TaskType": "Fight", "Name": "理智作战", "IsEnable": False, "StagePlan": ["1-7"]},
                {"TaskType": "Fight", "Name": "理智作战", "IsEnable": False, "StagePlan": ["AP-5"]},
                {"TaskType": "Mall", "Name": "信用收支", "IsEnable": False, "Shopping": True, "VisitFriends": True},
                {"TaskType": "Award", "Name": "领取奖励", "IsEnable": False},
                {
                    "TaskType": "Roguelike",
                    "Name": "自动肉鸽",
                    "IsEnable": True,
                    "Theme": "JieGarden",
                    "Mode": "Exp",
                    "Squad": "指挥分队",
                    "Roles": "稳扎稳打",
                    "StartCount": 99999,
                    "StartingOpers": [{"Name": "维什戴尔"}],
                },
                {
                    "$type": "OperProgressTask",
                    "Plans": [
                        {"Role": "Sniper", "Name": "蕾缪安", "Elite": 0, "SkillLevel": 0, "SkillMastery": [3, 3, 0], "ShowRole": False},
                        {"Role": "Support", "Name": "电弧", "Elite": 2, "SkillLevel": 7, "SkillMastery": [0, 3, 0], "ShowRole": False},
                        {"Role": "Caster", "Name": "林", "Elite": 0, "SkillLevel": 0, "SkillMastery": [0, 0, 3], "ShowRole": False},
                    ],
                    "Name": "",
                    "IsEnable": True,
                    "TaskType": "OperProgress",
                },
            ],
            "Gui": {
                "ConnectSettings": {
                    "Config": "MuMuPlayer12",
                    "Address": "127.0.0.1:16384",
                    "AdbPath": "adb.exe",
                    "TouchMode": "MiniTouch",
                    "AutoDetect": False,
                },
                "StartUpSettings": {
                    "RunDirectly": True,
                    "StartEmulator": True,
                    "EmulatorWaitSeconds": 60,
                },
                "PostActions": "ExitEmulator, ExitSelf",
            },
        }
    },
}


class MaaConfigAndLogTests(unittest.IsolatedAsyncioTestCase):
    def test_config_read_update_and_backup_without_maacore_translation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            maa_dir = Path(td)
            cfg_dir = maa_dir / "config"
            cfg_dir.mkdir(parents=True)
            cfg_path = cfg_dir / "gui.new.json"
            # Write with UTF-8 BOM to ensure BOM preservation works
            cfg_path.write_bytes(json.dumps(SAMPLE_GUI_NEW_JSON, ensure_ascii=False, indent=2).encode("utf-8-sig"))

            mgr = MaaConfigManager(maa_dir, guard_maa_gui_process=False)
            self.assertFalse(hasattr(mgr, "build_maacore_tasks"))

            summary = mgr.get_summary()
            self.assertEqual(summary["current_profile"], "Default")
            self.assertEqual(summary["total_tasks"], 9)
            self.assertEqual(summary["enabled_count"], 2)
            self.assertEqual(summary["enabled_maa_timers"], ["18:00 (Default)"])

            # Turn off Roguelike and turn on StartUp & Award
            upd = mgr.set_task_switches(by_type={"Roguelike": False, "StartUp": True, "Award": True})
            self.assertEqual(upd["enabled_count"], 3)
            self.assertTrue(Path(upd["backup_path"]).is_file())
            self.assertTrue(cfg_path.read_bytes().startswith(b"\xef\xbb\xbf"))

            # Enable only the second Fight slot (index 4 -> AP-5)
            upd2 = mgr.set_task_switches(by_index={4: True})
            self.assertEqual(upd2["enabled_count"], 4)

            # Unknown task type should raise and leave file unchanged
            with self.assertRaises(ValueError):
                mgr.set_task_switches(by_type={"NoSuchTask": True})

    def test_oper_progress_get_and_update_plans(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            maa_dir = Path(td)
            (maa_dir / "config").mkdir(parents=True)
            cfg_path = maa_dir / "config" / "gui.new.json"
            cfg_path.write_bytes(json.dumps(SAMPLE_GUI_NEW_JSON, ensure_ascii=False, indent=2).encode("utf-8-sig"))
            mgr = MaaConfigManager(maa_dir, guard_maa_gui_process=False)

            # 1. get returns ordered plans (0 elite/skill_level omitted = 不设目标)
            op_task = mgr.get_summary()["tasks"][8]
            self.assertEqual(op_task["task_type"], "OperProgress")
            self.assertEqual(op_task["plan_count"], 3)
            self.assertEqual(
                op_task["plans"][0],
                {"order": 1, "name": "蕾缪安", "role": "Sniper", "skill_mastery": [3, 3, 0]},
            )
            self.assertEqual(op_task["plans"][1]["elite"], 2)
            self.assertEqual(op_task["plans"][1]["skill_level"], 7)

            # 2. Combined remove + upsert(modify/merge/add) + reorder in one atomic write
            res = mgr.update_oper_progress(
                removes=["蕾缪安"],
                upserts=[
                    {"name": "林", "skill_mastery": [0, 2, 1], "merge": True},  # merge keeps the higher -> [0, 2, 3]
                    {"name": "阿米娅", "role": "Warrior", "elite": 2, "skill_mastery": [0, 3, 0], "show_role": True},
                ],
                order=[{"name": "阿米娅", "role": "Warrior"}, "林"],
            )
            self.assertTrue(res["changed"])
            self.assertTrue(Path(res["backup_path"]).is_file())
            self.assertTrue(cfg_path.read_bytes().startswith(b"\xef\xbb\xbf"))  # BOM preserved
            self.assertEqual([p["name"] for p in res["plans"]], ["阿米娅", "林", "电弧"])
            self.assertEqual(res["plans"][1]["skill_mastery"], [0, 2, 3])
            actions = [c["action"] for c in res["changes"]]
            self.assertEqual(actions, ["removed", "updated", "added", "reordered"])

            # Raw file keeps MAA's Plan schema & key order for new records
            raw = json.loads(cfg_path.read_bytes().decode("utf-8-sig"))
            new_plan = raw["Configurations"]["Default"]["TaskQueue"][8]["Plans"][0]
            self.assertEqual(list(new_plan.keys()), ["Role", "Name", "Elite", "SkillLevel", "SkillMastery", "ShowRole"])
            self.assertEqual(new_plan["Role"], "Warrior")
            self.assertTrue(new_plan["ShowRole"])
            self.assertEqual(new_plan["SkillLevel"], 0)

            # 3. position + not_found reporting + enable switch
            res2 = mgr.update_oper_progress(
                upserts=[{"name": "电弧", "position": 1}],
                order=["不存在的干员"],
                enable=False,
            )
            self.assertEqual(res2["plans"][0]["name"], "电弧")
            self.assertEqual(res2["not_found"], ["不存在的干员"])
            self.assertFalse(res2["enabled"])

            # 4. Validation mirrors MaaCore constraints; failures leave the file untouched
            before = cfg_path.read_bytes()
            with self.assertRaises(ValueError):
                mgr.update_oper_progress(upserts=[{"name": "林", "skill_level": 1}])
            with self.assertRaises(ValueError):
                mgr.update_oper_progress(upserts=[{"name": "林", "skill_mastery": [0, 4, 0]}])
            with self.assertRaises(ValueError):
                mgr.update_oper_progress(upserts=[{"name": "新人", "elite": 1}])  # new entry without role
            with self.assertRaises(ValueError):
                mgr.update_oper_progress(upserts=[{"name": "新人", "role": "Ninja", "elite": 1}])
            self.assertEqual(cfg_path.read_bytes(), before)

            # No-op update does not write a new backup
            res3 = mgr.update_oper_progress(order=["电弧"])
            self.assertFalse(res3["changed"])

    async def test_oper_progress_tool_resolves_names_and_syncs_training_plan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            maa_dir = root / "maa"
            (maa_dir / "config").mkdir(parents=True)
            cfg_path = maa_dir / "config" / "gui.new.json"
            cfg_path.write_text(json.dumps(SAMPLE_GUI_NEW_JSON, ensure_ascii=False, indent=2), encoding="utf-8")

            cfg = AppConfig()
            cfg.arknights.maa_dir = str(maa_dir)
            cfg.arknights.mock_mode = True
            cfg.arknights.guard_maa_gui_process = False
            cfg.arknights.gamedata_dir = str(root / "gamedata")
            cfg.arknights.plans_file = str(root / "plans.json")
            cfg.runtime.data_dir = str(root / "data")
            cfg.runtime.screenshot_dir = str(root / "shots")
            cfg.ensure_directories()

            reg = ToolRegistry()
            plugin = ArknightsPlugin(cfg, TaskManager())
            reg.register_plugin(plugin)
            await plugin.gamedata.ensure_loaded()
            ctx = SessionContext(session_id="test:oper_progress")

            # Training plan: 林 S3 专三 (skill3=10) + 伊内丝 E2 + S2 专二 (skill2=9) with level/module targets
            plugin.plan_store.add_or_update("伊内丝", {"elite": 2, "level": 60, "skill2": 9, "modules": {"Y": 2}})
            plugin.plan_store.add_or_update("林", {"elite": 2, "skill3": 10, "skill1": 7})

            res = await reg.execute(
                "arknights_maa_config",
                {"oper_progress": {"sync_from_training_plan": True, "remove": ["蕾缪安"]}},
                ctx,
            )
            self.assertFalse(res.is_error, res.output)
            out = res.output
            self.assertEqual(out["synced_from_training_plan"], ["伊内丝", "林"])
            names = [p["name"] for p in out["plans"]]
            self.assertEqual(names, ["伊内丝", "林", "电弧"])  # synced ones moved to front in plan priority
            ines = out["plans"][0]
            self.assertEqual(ines["role"], "Pioneer")  # role auto-resolved from CN gamedata
            self.assertEqual((ines["elite"], ines["skill_level"], ines["skill_mastery"]), (2, 7, [0, 2, 0]))
            lin = out["plans"][1]
            self.assertEqual(lin["skill_mastery"], [0, 0, 3])  # merged with existing [0,0,3]
            self.assertTrue(any("等级与模组" in w for w in out.get("warnings", [])))

            # get exposes plans through the same tool
            got = await reg.execute("arknights_maa_config", {"action": "get"}, ctx)
            op_task = next(t for t in got.output["tasks"] if t["task_type"] == "OperProgress")
            self.assertEqual(op_task["plan_count"], 3)

            # Hard validation against gamedata: 桃金娘 (4★) has only 2 skills
            bad = await reg.execute(
                "arknights_maa_config",
                {"oper_progress": {"upsert": [{"name": "桃金娘", "skill_mastery": [0, 0, 3]}]}},
                ctx,
            )
            self.assertTrue(bad.is_error)
            self.assertIn("2 个技能", bad.output["error"])

            # Explicit order through the tool (auto-detected update action)
            reordered = await reg.execute("arknights_maa_config", {"oper_progress": {"order": ["电弧"]}}, ctx)
            self.assertFalse(reordered.is_error, reordered.output)
            self.assertEqual(reordered.output["plans"][0]["name"], "电弧")

    def test_gui_log_run_summary_parser_filters_benign_toast_and_extracts_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            maa_dir = Path(td)
            dbg = maa_dir / "debug"
            dbg.mkdir(parents=True)
            log_path = dbg / "gui.log"

            old_part = (
                "[2026-12-01 06:00:01.000][INF][TaskQueueViewModel] <2> 完成任务: 旧记录\n"
                "[2026-12-01 06:00:02.000][ERR][TaskQueueViewModel] <2> 旧报错\n"
            )
            log_path.write_text(old_part, encoding="utf-8")
            start_offset = log_path.stat().st_size

            new_part = (
                "[2026-12-03 06:00:11.675][ERR][RootViewModel] <18> Toast 通知不可用, 用户在 Windows 设置中关闭了该应用的通知\n"
                '[2026-12-03 06:01:26.245][INF][TaskQueueViewModel] <2> 周计划今日未勾选\n'
                "[2026-12-03 06:01:26.246][INF][TaskQueueViewModel] <2> 理智作战: 理智作战 任务跳过\n"
                '[2026-12-03 06:01:26.247][INF][FightTaskUserControlModel] <2> GetFightStage: from ["PR-D-2","PR-A-2"], selected PR-D-2\n'
                "[2026-12-03 06:01:26.346][INF][TaskQueueViewModel] <2> 开始任务: 开始唤醒\n"
                "[2026-12-03 06:02:39.930][INF][TaskQueueViewModel] <2> 完成任务: 开始唤醒\n"
                "[2026-12-03 06:02:40.420][INF][TaskQueueViewModel] <2> 开始任务: 领取奖励\n"
                "[2026-12-03 06:03:10.000][INF][TaskQueueViewModel] <2> 完成任务: 领取奖励\n"
                "[2026-12-03 06:03:12.000][INF][TaskQueueViewModel] <2> 理智将在 2026-12-04 01:00 回满。(18h 57m 后)\n"
                "[2026-12-03 06:03:12.100][INF][TaskQueueViewModel] <2> Post actions: 退出 模拟器 -> 退出 MAA\n"
                "[2026-12-03 06:03:13.000][INF][Bootstrapper] <2> Shutdown called by `RunPostActionsCoreAsync`\n"
            )
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(new_part)

            reader = MaaLogReader(maa_dir)
            summary = reader.summarize_gui_run(
                since_dt=datetime(2026, 12, 3, 6, 0, 5),
                start_offset=start_offset,
            )
            self.assertTrue(summary["completed_cleanly"])
            self.assertEqual(summary["errors"], [])  # Benign Toast error ignored!
            self.assertEqual(summary["completed_tasks"], ["开始唤醒", "领取奖励"])
            self.assertEqual(summary["selected_stages"], ["PR-D-2"])
            self.assertEqual(summary["skipped_tasks"], ["理智作战（周计划今日未勾选）"])
            self.assertIn("PR-D-2", summary["summary_text"])
            self.assertIn("退出 模拟器", summary["post_actions"])

    def test_load_maa_resources_native_loads_cache_when_present(self) -> None:
        class _FakeDll:
            def __init__(self) -> None:
                self.calls: list[str] = []

            def AsstLoadResource(self, path_bytes: bytes) -> int:
                self.calls.append(path_bytes.decode("utf-8"))
                return 1

        with tempfile.TemporaryDirectory() as td:
            maa_dir = Path(td)
            dll1 = _FakeDll()
            loaded1 = _load_maa_resources_native(dll1, maa_dir)
            self.assertEqual(loaded1, [maa_dir])
            self.assertEqual(dll1.calls, [str(maa_dir)])

            # Now create cache/resource -> should load both maa_dir and maa_dir/cache
            (maa_dir / "cache" / "resource").mkdir(parents=True)
            dll2 = _FakeDll()
            loaded2 = _load_maa_resources_native(dll2, maa_dir)
            self.assertEqual(loaded2, [maa_dir, maa_dir / "cache"])
            self.assertEqual(dll2.calls, [str(maa_dir), str(maa_dir / "cache")])

    async def test_run_daily_native_maa_exe_lifecycle_stop_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            maa_dir = root / "maa"
            (maa_dir / "debug").mkdir(parents=True)

            # 1. Mock MAA.exe script that appends gui.log and exits 0
            ok_script = root / "fake_maa_ok.py"
            ok_script.write_text(
                "import datetime, pathlib\n"
                "now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.000')\n"
                "p = pathlib.Path('debug/gui.log')\n"
                "with p.open('a', encoding='utf-8') as f:\n"
                "    f.write(f'[{now}][INF][TaskQueueViewModel] <2> 开始任务: 开始唤醒\\n')\n"
                "    f.write(f'[{now}][INF][TaskQueueViewModel] <2> 完成任务: 开始唤醒\\n')\n"
                "    f.write(f'[{now}][INF][TaskQueueViewModel] <2> Post actions: 退出 模拟器 -> 退出 MAA\\n')\n",
                encoding="utf-8",
            )

            cfg = AppConfig()
            cfg.arknights.maa_dir = str(maa_dir)
            cfg.arknights.mock_mode = True
            cfg.runtime.data_dir = str(root / "data")
            cfg.runtime.screenshot_dir = str(root / "shots")
            cfg.ensure_directories()

            mgr = TaskManager()
            reg = ToolRegistry()
            plugin = ArknightsPlugin(
                cfg,
                mgr,
                maa_exe_command_override=[sys.executable, str(ok_script)],
            )
            reg.register_plugin(plugin)

            ctx = SessionContext(session_id="test:daily")
            res = await reg.execute("arknights_run_daily", {"timeout_minutes": 1}, ctx)
            self.assertFalse(res.is_error)
            self.assertTrue(res.output["started"])
            tid = res.output["task_id"]

            rec, completed = await mgr.wait_for_task(tid, timeout_seconds=10.0)
            self.assertTrue(completed)
            assert rec is not None
            self.assertEqual(rec.status, TaskStatus.SUCCEEDED)
            self.assertTrue(rec.metadata.get("maa_ok"))
            self.assertIn("开始唤醒", rec.metadata.get("completed_tasks", []))
            self.assertIn("开始唤醒", rec.metadata.get("gui_log_summary", ""))

            # 2. Mock long-running MAA.exe stopped via task_stop
            sleep_script = root / "fake_maa_sleep.py"
            sleep_script.write_text("import time; time.sleep(30)\n", encoding="utf-8")
            plugin._maa_exe_command_override = [sys.executable, str(sleep_script)]

            res2 = await reg.execute("arknights_run_daily", {"timeout_minutes": 5}, ctx)
            self.assertFalse(res2.is_error)
            tid2 = res2.output["task_id"]
            await asyncio.sleep(0.2)
            ok_stop, _ = await mgr.cancel_task(tid2)
            self.assertTrue(ok_stop)
            rec2 = mgr.get(tid2)
            assert rec2 is not None
            self.assertEqual(rec2.status, TaskStatus.CANCELLED)

            # 3. Mock long-running MAA.exe hitting timeout_minutes=0.05 (3s)
            res3 = await reg.execute("arknights_run_daily", {"timeout_minutes": 0.05}, ctx)
            self.assertFalse(res3.is_error)
            tid3 = res3.output["task_id"]
            rec3, done3 = await mgr.wait_for_task(tid3, timeout_seconds=12.0)
            self.assertTrue(done3)
            assert rec3 is not None
            self.assertFalse(rec3.metadata.get("maa_ok"))
            self.assertIn("超时", rec3.result_summary)

    def test_log_reader_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            maa_dir = Path(td)
            dbg = maa_dir / "debug"
            dbg.mkdir(parents=True)
            (dbg / "gui.log").write_text(
                "[2026-12-01 06:01:18][INF] Start\n"
                "[2026-12-01 06:01:42][ERR][TaskQueueViewModel] 任务出错: 自动肉鸽\n",
                encoding="utf-8",
            )
            (dbg / "asst.log").write_text(
                "[2026-12-01 06:01:20][ERR] load external_renderer_ipc.dll failed error 126\n"
                '[2026-12-01 06:01:42][ERR] SubTaskError {"taskchain":"Roguelike","pre_task":"JieGarden@Roguelike@GameStart"}\n',
                encoding="utf-8",
            )

            reader = MaaLogReader(maa_dir)
            res = reader.read_logs(only_errors=True)
            self.assertEqual(res["files"]["gui.log"]["returned_lines"], 1)
            self.assertEqual(res["files"]["asst.log"]["returned_lines"], 2)
            self.assertTrue(any("external_renderer_ipc.dll" in d for d in res["diagnostics"]))
            self.assertTrue(any("自动肉鸽" in d for d in res["diagnostics"]))


if __name__ == "__main__":
    unittest.main()
