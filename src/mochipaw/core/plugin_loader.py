from __future__ import annotations

import importlib
import inspect
import logging
from typing import TYPE_CHECKING, Any

from mochipaw.core.plugin import MochiPlugin

if TYPE_CHECKING:
    from mochipaw.config import AppConfig
    from mochipaw.core.task_manager import TaskManager

logger = logging.getLogger(__name__)


def _load_plugin_from_spec(spec: str, config: AppConfig, task_manager: TaskManager) -> MochiPlugin:
    raw = (spec or "").strip()
    if ":" not in raw:
        raise ValueError(f"Invalid plugin module spec {spec!r} (expected 'package.module:ClassOrFactory').")
    mod_name, attr_path = raw.split(":", 1)
    mod_name = mod_name.strip()
    attr_path = attr_path.strip()
    if not mod_name or not attr_path:
        raise ValueError(f"Invalid plugin module spec {spec!r} (expected 'package.module:ClassOrFactory').")

    module = importlib.import_module(mod_name)
    target: Any = module
    for part in attr_path.split("."):
        target = getattr(target, part)

    if inspect.isclass(target) and issubclass(target, MochiPlugin):
        instance = target(config=config, task_manager=task_manager)
    elif callable(target):
        instance = target(config=config, task_manager=task_manager)
    else:
        raise TypeError(f"Plugin target {spec!r} must be a MochiPlugin subclass or callable factory.")

    if not isinstance(instance, MochiPlugin):
        raise TypeError(f"Plugin factory {spec!r} returned {type(instance).__name__}, expected MochiPlugin.")
    return instance


def load_configured_plugins(
    config: AppConfig,
    task_manager: TaskManager,
    *,
    include_host_device: bool = False,
) -> list[MochiPlugin]:
    """Instantiate enabled built-in and dynamically configured plugins lazily."""
    disabled = {name.strip().lower() for name in (config.plugins.disabled or []) if str(name).strip()}
    loaded: list[MochiPlugin] = []
    seen_names: set[str] = set()
    host_device: Any = None

    if include_host_device and "host_device" not in disabled:
        from mochipaw.games.runtime.device_plugin import HostDevicePlugin

        host_device = HostDevicePlugin(config=config, task_manager=task_manager)
        host_device.ensure_directories()
        loaded.append(host_device)
        seen_names.add(host_device.name.strip().lower())

    if config.arknights.enabled and "arknights" not in disabled:
        from mochipaw.games.arknights.plugin import ArknightsPlugin

        plugin = ArknightsPlugin(
            config=config,
            task_manager=task_manager,
            adb=host_device.adb if host_device is not None else None,
            mumu=host_device.mumu if host_device is not None else None,
            host_device=host_device,
            register_device_tools=host_device is None,
        )
        plugin.ensure_directories()
        loaded.append(plugin)
        seen_names.add(plugin.name.strip().lower())

    for spec in config.plugins.modules or []:
        spec_str = str(spec or "").strip()
        if not spec_str:
            continue
        plugin = _load_plugin_from_spec(spec_str, config, task_manager)
        pname = plugin.name.strip().lower()
        if pname in disabled:
            logger.info("Skipping disabled plugin '%s' (%s).", plugin.name, spec_str)
            continue
        if pname in seen_names:
            raise ValueError(f"Duplicate plugin name {plugin.name!r} while loading {spec_str!r}.")
        plugin.ensure_directories()
        loaded.append(plugin)
        seen_names.add(pname)

    return loaded


__all__ = ["load_configured_plugins"]
