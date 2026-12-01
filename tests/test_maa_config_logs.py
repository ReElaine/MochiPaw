from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from autoarkknights.games.arknights.maa_config import MaaConfigManager
from autoarkknights.games.arknights.maa_logs import MaaLogReader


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


class MaaConfigAndLogTests(unittest.TestCase):
    def test_config_read_update_backup_and_build_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            maa_dir = Path(td)
            cfg_dir = maa_dir / "config"
            cfg_dir.mkdir(parents=True)
            cfg_path = cfg_dir / "gui.new.json"
            # Write with UTF-8 BOM to ensure BOM preservation works
            cfg_path.write_bytes(json.dumps(SAMPLE_GUI_NEW_JSON, ensure_ascii=False, indent=2).encode("utf-8-sig"))

            mgr = MaaConfigManager(maa_dir, guard_maa_gui_process=False)
            summary = mgr.get_summary()
            self.assertEqual(summary["current_profile"], "Default")
            self.assertEqual(summary["total_tasks"], 8)
            self.assertEqual(summary["enabled_count"], 1)
            self.assertEqual(summary["enabled_maa_timers"], ["18:00 (Default)"])

            # Turn off Roguelike and turn on StartUp & Award
            upd = mgr.set_task_switches(by_type={"Roguelike": False, "StartUp": True, "Award": True})
            self.assertEqual(upd["enabled_count"], 2)
            self.assertTrue(Path(upd["backup_path"]).is_file())
            self.assertTrue(cfg_path.read_bytes().startswith(b"\xef\xbb\xbf"))

            # Enable only the second Fight slot (index 4 -> AP-5)
            upd2 = mgr.set_task_switches(by_index={4: True})
            self.assertEqual(upd2["enabled_count"], 3)

            tasks = mgr.build_maacore_tasks(client_type="Bilibili")
            self.assertEqual([t[0] for t in tasks], ["StartUp", "Fight", "Award"])
            self.assertEqual(tasks[1][1]["stage"], "AP-5")

            # Unknown task type should raise and leave file unchanged
            with self.assertRaises(ValueError):
                mgr.set_task_switches(by_type={"NoSuchTask": True})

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
