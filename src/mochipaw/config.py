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
    auto_update_resource_on_startup: bool = False
    # --- Operator Training Planner (Issue #3) ---
    skland_cred: str = ""
    skland_sign_token: str = ""
    skland_hg_token: str = ""
    skland_uid: str = ""
    skland_channel: str = "auto"  # "auto" (match emulator package), "official", or "bilibili"
    gamedata_dir: str = r"data\arknights_gamedata"
    plans_file: str = r"data\arknights_plans.json"
    depot_cache_file: str = r"data\depot_cache.json"
    penguin_planner_url: str = "https://planner.penguin-stats.io/plan"
    penguin_api_base: str = "https://penguin-stats.cn/PenguinStats/api/v2"
    default_uploader_id: str = "7661"


@dataclass
class QQOfficialConfig:
    app_id: str = ""
    client_secret: str = ""
    sandbox: bool = False
    allowed_openids: list[str] = field(default_factory=list)
    passive_reply_window_seconds: int = 280
    inbound_media_dir: str = r"data\qq_inbound"
    inbound_max_file_bytes: int = 10 * 1024 * 1024
    inbound_allowed_extensions: list[str] = field(default_factory=list)
    # Outbound file sending via qq_send_file (QQ rich media file_type=4)
    outbound_media_dir: str = r"data\qq_outbox"
    outbound_max_file_bytes: int = 50 * 1024 * 1024
    outbound_allowed_roots: list[str] = field(default_factory=list)  # empty -> runtime.data_dir + outbound_media_dir
    markdown_mode: str = "auto"  # "auto" | "native" | "image" | "text"
    streaming_enabled: bool = True  # Use QQ native C2C /stream_messages (replace + markdown)
    stream_throttle_ms: int = 500  # Minimum 300ms per QQ Open Platform rate limits
    api_base_url: str = ""
    token_url: str = "https://bots.qq.com/app/getAppAccessToken"


@dataclass
class AcpBridgeConfig:
    backend: str = "agy"  # "agy" (Antigravity CLI), "dsh" (DeepSeek Harness ACP), or "codex" (Codex App Server)
    agy_bin: str = "agy"
    dsh_bin: str = "dsh"
    dsh_profile: str = "acp"
    dsh_patch: str = ""  # Optional extra Cordis YAML patch file for DSH (--patch)
    codex_bin: str = "codex"
    codex_sandbox: str = "workspace-write"  # "read-only" | "workspace-write" | "danger-full-access"
    codex_approval_policy: str = "never"  # "never" | "on-request" | "on-failure" | "untrusted"
    protocol: str = "acp"  # "acp" (live mid-turn steering + hot model switch) or "stream-json"
    workdir: str = "."
    proxy_url: str = "auto"  # "auto" (read Windows system proxy), explicit URL, or "none"
    model: str = ""
    effort: str = ""
    mode: str = "auto"
    dangerously_skip_permissions: bool = False
    idle_timeout_seconds: int = -1  # <0: always keep warm; 0: close after each turn; >0: idle sleep seconds
    prewarm_on_startup: bool = True
    progress_hint_seconds: int = 0  # 0: disabled (no robotic mid-turn system prompt)
    turn_timeout_seconds: int = 600
    turn_max_wall_seconds: int = 1800  # absolute wall-clock cap per turn even with progress (<=0 disables)
    auto_compact_enabled: bool = True
    auto_compact_threshold_tokens: int = 260000
    auto_compact_threshold_ratio: float = 0.55
    auto_compact_idle_delay_seconds: int = 75
    auto_compact_cooldown_seconds: int = 600
    auto_compact_notify: bool = True
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 8765
    mcp_path: str = "/mcp"
    mcp_token: str = ""
    reverse_wakeup_enabled: bool = True
    max_auto_callbacks: int = 8
    sessions_file: str = r"data\acp_sessions.json"
    personas: dict[str, str] = field(default_factory=dict)  # e.g. {"gemini": "personas/gemini.md", "claude": "personas/claude.md"}


AgyBridgeConfig = AcpBridgeConfig


@dataclass
class RuntimeConfig:
    data_dir: str = "data"
    screenshot_dir: str = r"data\screenshots"
    log_level: str = "INFO"


@dataclass(init=False)
class AppConfig:
    llm: LLMConfig = field(default_factory=LLMConfig)
    onebot: OneBotConfig = field(default_factory=OneBotConfig)
    qq_official: QQOfficialConfig = field(default_factory=QQOfficialConfig)
    acp_bridge: AcpBridgeConfig = field(default_factory=AcpBridgeConfig)
    emulator: EmulatorConfig = field(default_factory=EmulatorConfig)
    arknights: ArknightsConfig = field(default_factory=ArknightsConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)

    def __init__(
        self,
        llm: LLMConfig | None = None,
        onebot: OneBotConfig | None = None,
        qq_official: QQOfficialConfig | None = None,
        acp_bridge: AcpBridgeConfig | None = None,
        emulator: EmulatorConfig | None = None,
        arknights: ArknightsConfig | None = None,
        runtime: RuntimeConfig | None = None,
        *,
        agy_bridge: AcpBridgeConfig | None = None,
    ) -> None:
        self.llm = llm if llm is not None else LLMConfig()
        self.onebot = onebot if onebot is not None else OneBotConfig()
        self.qq_official = qq_official if qq_official is not None else QQOfficialConfig()
        if acp_bridge is not None:
            self.acp_bridge = acp_bridge
        elif agy_bridge is not None:
            self.acp_bridge = agy_bridge
        else:
            self.acp_bridge = AcpBridgeConfig()
        self.emulator = emulator if emulator is not None else EmulatorConfig()
        self.arknights = arknights if arknights is not None else ArknightsConfig()
        self.runtime = runtime if runtime is not None else RuntimeConfig()

    @property
    def agy_bridge(self) -> AcpBridgeConfig:
        return self.acp_bridge

    @agy_bridge.setter
    def agy_bridge(self, value: AcpBridgeConfig) -> None:
        self.acp_bridge = value

    def ensure_directories(self) -> None:
        Path(self.runtime.data_dir).mkdir(parents=True, exist_ok=True)
        Path(self.runtime.screenshot_dir).mkdir(parents=True, exist_ok=True)
        Path(self.arknights.copilot_cache_dir).mkdir(parents=True, exist_ok=True)
        Path(self.arknights.gamedata_dir).mkdir(parents=True, exist_ok=True)
        Path(self.qq_official.inbound_media_dir).mkdir(parents=True, exist_ok=True)
        Path(self.qq_official.outbound_media_dir).mkdir(parents=True, exist_ok=True)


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

    qq_raw = dict(expanded.get("qq_official") or {})
    if "allowed_openids" in qq_raw and qq_raw["allowed_openids"] is not None:
        qq_raw["allowed_openids"] = [str(x).strip() for x in qq_raw["allowed_openids"] if str(x).strip()]
    if "inbound_max_file_bytes" in qq_raw and qq_raw["inbound_max_file_bytes"] is not None:
        qq_raw["inbound_max_file_bytes"] = int(qq_raw["inbound_max_file_bytes"])
    if "inbound_allowed_extensions" in qq_raw and qq_raw["inbound_allowed_extensions"] is not None:
        qq_raw["inbound_allowed_extensions"] = [
            str(x).strip() for x in qq_raw["inbound_allowed_extensions"] if str(x).strip()
        ]
    if "outbound_max_file_bytes" in qq_raw and qq_raw["outbound_max_file_bytes"] is not None:
        qq_raw["outbound_max_file_bytes"] = int(qq_raw["outbound_max_file_bytes"])
    if "outbound_allowed_roots" in qq_raw:
        qq_raw["outbound_allowed_roots"] = [
            str(x).strip() for x in (qq_raw["outbound_allowed_roots"] or []) if str(x).strip()
        ]
    if "app_id" in qq_raw and qq_raw["app_id"] is not None:
        qq_raw["app_id"] = str(qq_raw["app_id"]).strip()
    if "client_secret" in qq_raw and qq_raw["client_secret"] is not None:
        qq_raw["client_secret"] = str(qq_raw["client_secret"]).strip()

    legacy_agy = expanded.get("agy_bridge")
    modern_acp = expanded.get("acp_bridge")
    bridge_raw: dict[str, Any] = {}
    if isinstance(legacy_agy, dict):
        bridge_raw.update(legacy_agy)
    if isinstance(modern_acp, dict):
        bridge_raw.update(modern_acp)

    backend = str(bridge_raw.get("backend") or "agy").strip().lower() or "agy"
    if backend not in ("agy", "dsh", "codex"):
        raise ValueError(f"Unsupported acp_bridge.backend: {backend!r} (expected 'agy', 'dsh', or 'codex').")
    bridge_raw["backend"] = backend
    for key in (
        "agy_bin",
        "dsh_bin",
        "dsh_profile",
        "dsh_patch",
        "codex_bin",
        "codex_sandbox",
        "codex_approval_policy",
        "protocol",
        "workdir",
        "proxy_url",
        "model",
        "effort",
        "mode",
    ):
        if key in bridge_raw and bridge_raw[key] is not None:
            bridge_raw[key] = str(bridge_raw[key]).strip()

    for int_key in (
        "turn_timeout_seconds",
        "turn_max_wall_seconds",
        "auto_compact_threshold_tokens",
        "auto_compact_idle_delay_seconds",
        "auto_compact_cooldown_seconds",
    ):
        if int_key in bridge_raw and bridge_raw[int_key] is not None:
            bridge_raw[int_key] = int(bridge_raw[int_key])

    if "auto_compact_threshold_ratio" in bridge_raw and bridge_raw["auto_compact_threshold_ratio"] is not None:
        bridge_raw["auto_compact_threshold_ratio"] = float(bridge_raw["auto_compact_threshold_ratio"])

    for bool_key in ("auto_compact_enabled", "auto_compact_notify"):
        if bool_key in bridge_raw and bridge_raw[bool_key] is not None:
            raw_b = bridge_raw[bool_key]
            if isinstance(raw_b, str):
                bridge_raw[bool_key] = raw_b.strip().lower() in ("1", "true", "yes", "on")
            else:
                bridge_raw[bool_key] = bool(raw_b)

    if "codex_sandbox" in bridge_raw:
        sandbox_val = (bridge_raw["codex_sandbox"] or "workspace-write").strip().lower() or "workspace-write"
        if sandbox_val not in ("read-only", "workspace-write", "danger-full-access"):
            raise ValueError(
                f"Unsupported acp_bridge.codex_sandbox: {sandbox_val!r} "
                "(expected 'read-only', 'workspace-write', or 'danger-full-access')."
            )
        bridge_raw["codex_sandbox"] = sandbox_val

    if "personas" in bridge_raw:
        if isinstance(bridge_raw["personas"], dict):
            bridge_raw["personas"] = {
                str(k).strip().lower(): str(v).strip()
                for k, v in bridge_raw["personas"].items()
                if str(k).strip() and str(v).strip()
            }
        else:
            bridge_raw.pop("personas", None)

    ark_raw = dict(expanded.get("arknights") or {})
    for secret_key in ("skland_cred", "skland_sign_token", "skland_hg_token", "skland_uid", "skland_channel", "default_uploader_id"):
        if secret_key in ark_raw and ark_raw[secret_key] is not None:
            ark_raw[secret_key] = str(ark_raw[secret_key]).strip()

    cfg = AppConfig(
        llm=_construct(LLMConfig, expanded.get("llm")),
        onebot=_construct(OneBotConfig, onebot_raw),
        qq_official=_construct(QQOfficialConfig, qq_raw),
        acp_bridge=_construct(AcpBridgeConfig, bridge_raw),
        emulator=_construct(EmulatorConfig, expanded.get("emulator")),
        arknights=_construct(ArknightsConfig, ark_raw),
        runtime=_construct(RuntimeConfig, expanded.get("runtime")),
    )
    return cfg
