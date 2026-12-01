from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")


def load_dotenv(dotenv_path: Path | str = ".env") -> None:
    """Load simple KEY=VALUE pairs from a .env file into os.environ if not already set."""
    path = Path(dotenv_path)
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        def _repl(match: re.Match[str]) -> str:
            var_name = match.group(1)
            default = match.group(2)
            env_val = os.environ.get(var_name)
            if env_val is not None:
                return env_val
            if default is not None:
                return default
            return ""

        return _ENV_PATTERN.sub(_repl, value)
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    return value


@dataclass
class LLMConfig:
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o"
    temperature: float = 0.2
    max_tokens: int = 4096
    timeout_seconds: float = 90.0
    max_tool_steps: int = 15
    max_history_messages: int = 30
    max_images_in_context: int = 2
    vision_max_width: int = 1280
    vision_jpeg_quality: int = 75
    system_prompt_extra: str = ""


@dataclass
class OneBotConfig:
    host: str = "127.0.0.1"
    port: int = 8080
    ws_path: str = "/onebot/v11/ws"
    access_token: str = ""
    allowed_users: list[int] = field(default_factory=list)
    allowed_groups: list[int] = field(default_factory=list)
    group_require_at: bool = True
    command_prefixes: list[str] = field(default_factory=lambda: ["/", "!"])
    notify_user_id: int | None = None


@dataclass
class EmulatorConfig:
    mumu_manager_path: str = r"C:\Program Files\Netease\MuMu\nx_main\MuMuManager.exe"
    mumu_main_path: str = r"C:\Program Files\Netease\MuMu\nx_main\MuMuNxMain.exe"
    mumu_index: int = 0
    adb_path: str = r"D:\MAA\adb\platform-tools\adb.exe"
    adb_address: str = "127.0.0.1:16384"
    arknights_package: str = "com.hypergryph.arknights.bilibili"


@dataclass
class ArknightsConfig:
    enabled: bool = True
    maa_dir: str = r"D:\MAA"
    touch_mode: str = "MiniTouch"
    connect_config: str = "General"
    mock_mode: bool = False
    prts_base_url: str = "https://prts.maa.plus"
    copilot_cache_dir: str = r"data\copilots"
    guard_maa_gui_process: bool = True


@dataclass
class RuntimeConfig:
    data_dir: str = "data"
    screenshot_dir: str = r"data\screenshots"
    log_level: str = "INFO"


@dataclass
class AppConfig:
    llm: LLMConfig = field(default_factory=LLMConfig)
    onebot: OneBotConfig = field(default_factory=OneBotConfig)
    emulator: EmulatorConfig = field(default_factory=EmulatorConfig)
    arknights: ArknightsConfig = field(default_factory=ArknightsConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)

    def ensure_directories(self) -> None:
        Path(self.runtime.data_dir).mkdir(parents=True, exist_ok=True)
        Path(self.runtime.screenshot_dir).mkdir(parents=True, exist_ok=True)
        Path(self.arknights.copilot_cache_dir).mkdir(parents=True, exist_ok=True)


def _construct(cls: type, data: dict[str, Any] | None) -> Any:
    if not data:
        return cls()
    valid_fields = set(cls.__dataclass_fields__.keys())
    filtered = {k: v for k, v in data.items() if k in valid_fields}
    return cls(**filtered)


def load_config(
    config_path: Path | str = "config.yaml",
    dotenv_path: Path | str | None = ".env",
) -> AppConfig:
    """Load YAML configuration with ${ENV_VAR} expansion."""
    if dotenv_path is not None:
        load_dotenv(dotenv_path)

    path = Path(config_path)
    if not path.is_file():
        raise FileNotFoundError(
            f"Configuration file not found: {path}. Copy config.example.yaml to config.yaml first."
        )

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    expanded = _expand_env(raw)

    onebot_raw = dict(expanded.get("onebot") or {})
    if "allowed_users" in onebot_raw and onebot_raw["allowed_users"] is not None:
        onebot_raw["allowed_users"] = [int(u) for u in onebot_raw["allowed_users"]]
    if "allowed_groups" in onebot_raw and onebot_raw["allowed_groups"] is not None:
        onebot_raw["allowed_groups"] = [int(g) for g in onebot_raw["allowed_groups"]]
    if onebot_raw.get("notify_user_id") is not None:
        onebot_raw["notify_user_id"] = int(onebot_raw["notify_user_id"])

    cfg = AppConfig(
        llm=_construct(LLMConfig, expanded.get("llm")),
        onebot=_construct(OneBotConfig, onebot_raw),
        emulator=_construct(EmulatorConfig, expanded.get("emulator")),
        arknights=_construct(ArknightsConfig, expanded.get("arknights")),
        runtime=_construct(RuntimeConfig, expanded.get("runtime")),
    )
    return cfg
