from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mochipaw.config import AppConfig, ArknightsConfig, RuntimeConfig
from mochipaw.core.plugin_loader import load_configured_plugins
from mochipaw.core.registry import ToolRegistry
from mochipaw.core.task_manager import TaskManager
from mochipaw.games.arknights.maacore import MaaCoreEngine, _NativeMaaCoreWorker
from mochipaw.games.arknights.plugin import ArknightsPlugin
from mochipaw.games.runtime.device_plugin import HostDevicePlugin
from mochipaw.room import RoomHTTPServer as RoomHTTPServerPkg
from mochipaw.room.discussion import RoomDiscussionMixin
from mochipaw.room.dispatch import RoomDispatchMixin
from mochipaw.room.election_runner import RoomElectionMixin
from mochipaw.room.http_server import RoomHTTPServer
from mochipaw.room.hub import RoomHTTPServer as RoomHTTPServerHub, RoomHub


class Stage5ArchitectureSlimTests(unittest.TestCase):
    def test_arknights_plugin_delegates_device_tools_to_host_device_without_duplication(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        self.assertFalse((repo / "src" / "mochipaw" / "games" / "arknights" / "tools_screen.py").exists())

        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                arknights=ArknightsConfig(enabled=True, mock_mode=True),
                runtime=RuntimeConfig(data_dir=td, screenshot_dir=str(Path(td) / "shots")),
            )
            tm = TaskManager()

            # Standalone mode (register_device_tools=True) delegates 4 shared device tools to HostDevicePlugin
            reg_standalone = ToolRegistry()
            ark = ArknightsPlugin(cfg, tm, register_device_tools=True)
            self.assertIsInstance(ark._device, HostDevicePlugin)
            reg_standalone.register_plugin(ark)
            names_standalone = set(reg_standalone.list_tool_names())
            for shared_name in ("emulator_control", "screen_capture", "screen_act", "task_manage"):
                self.assertIn(shared_name, names_standalone)
            self.assertIn("arknights_copilot", names_standalone)
            self.assertIn("arknights_maa_config", names_standalone)

            # GameHub mode (include_host_device=True) shares ONE HostDevicePlugin instance with ArknightsPlugin
            plugins = load_configured_plugins(cfg, TaskManager(), include_host_device=True)
            by_name = {p.name: p for p in plugins}
            self.assertIn("host_device", by_name)
            self.assertIn("arknights", by_name)
            host_dev = by_name["host_device"]
            ark_shared = by_name["arknights"]
            assert isinstance(ark_shared, ArknightsPlugin)
            self.assertIs(ark_shared._device, host_dev)
            self.assertIs(ark_shared.adb, host_dev.adb)
            self.assertIs(ark_shared.mumu, host_dev.mumu)

            reg_hub = ToolRegistry()
            for p in plugins:
                reg_hub.register_plugin(p)
            self.assertEqual(set(reg_hub.list_tool_names()), names_standalone)

    def test_maacore_parent_engine_holds_no_native_dll_handles(self) -> None:
        eng = MaaCoreEngine(
            maa_dir=r"D:\MAA",
            adb_path="adb",
            adb_address="127.0.0.1:16384",
            mock_mode=False,
            isolate_process=False,  # Deprecated kwarg accepted safely but worker isolation is always enforced
        )
        self.assertTrue(eng.isolate_process)
        self.assertFalse(hasattr(eng, "_dll"))
        self.assertFalse(hasattr(eng, "_handle"))
        self.assertFalse(hasattr(eng, "_load_native"))
        self.assertTrue(hasattr(_NativeMaaCoreWorker, "_load_native"))

    def test_room_package_modular_split_and_backward_compat_imports(self) -> None:
        self.assertTrue(issubclass(RoomHub, RoomDispatchMixin))
        self.assertTrue(issubclass(RoomHub, RoomDiscussionMixin))
        self.assertTrue(issubclass(RoomHub, RoomElectionMixin))
        self.assertIs(RoomHTTPServer, RoomHTTPServerHub)
        self.assertIs(RoomHTTPServer, RoomHTTPServerPkg)

        repo = Path(__file__).resolve().parents[1]
        hub_lines = len((repo / "src" / "mochipaw" / "room" / "hub.py").read_text(encoding="utf-8").splitlines())
        self.assertLess(hub_lines, 2000)


if __name__ == "__main__":
    unittest.main()
