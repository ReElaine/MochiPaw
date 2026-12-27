from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")
_MCP_SERVER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


def validate_mcp_server_name(raw_name: str) -> str:
    """Validate an external MCP server identifier (safe for TOML dotted overrides and reserved-name free)."""
    name = str(raw_name or "").strip()
    if not _MCP_SERVER_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"Invalid external MCP server name {raw_name!r} (allowed: letters, digits, '_', '-').")
    if name.lower() == "mochipaw":
        raise ValueError("External MCP server name 'mochipaw' is reserved for the built-in server.")
    return name


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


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
    copilot_cache_dir: str = r"data\services\arknights\copilots"
    maa_update_dir: str = r"data\services\arknights\maa_updates"
    guard_maa_gui_process: bool = True
    scheduled_task_name: str = ""
    auto_update_resource_on_startup: bool = False
    # --- Operator Training Planner (Issue #3) ---
    skland_cred: str = ""
    skland_sign_token: str = ""
    skland_hg_token: str = ""
    skland_uid: str = ""
    skland_channel: str = "auto"  # "auto" (match emulator package), "official", or "bilibili"
    gamedata_dir: str = r"data\services\arknights\arknights_gamedata"
    plans_file: str = r"data\services\arknights\arknights_plans.json"
    depot_cache_file: str = r"data\services\arknights\depot_cache.json"
    penguin_planner_url: str = "https://planner.penguin-stats.io/plan"
    penguin_api_base: str = "https://penguin-stats.cn/PenguinStats/api/v2"
    default_uploader_id: str = "7661"


@dataclass
class QQOfficialConfig:
    app_id: str = ""
    client_secret: str = ""
    sandbox: bool = False
    allowed_openids: list[str] = field(default_factory=list)
    user_names: dict[str, str] = field(default_factory=dict)  # user_openid -> configured display name for C2C/direct chat
    group_enabled: bool = False
    allowed_group_openids: list[str] = field(default_factory=list)
    allowed_group_member_openids: list[str] = field(default_factory=list)
    allowed_group_admin_openids: list[str] = field(default_factory=list)
    group_require_mention: bool = False
    group_allow_active_fallback: bool = False
    group_passive_reply_window_seconds: int = 3500
    passive_reply_window_seconds: int = 3500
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
class ExternalMCPServerConfig:
    enabled: bool = True
    transport: str = ""  # "http" | "stdio" (auto-inferred from url / command when empty)
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    bearer_token: str = ""
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""
    startup_timeout_sec: int = 30
    tool_timeout_sec: int = 120

    def effective_transport(self) -> str:
        t = (self.transport or "").strip().lower()
        if t in ("http", "streamable-http", "streamable_http", "sse"):
            return "http"
        if t == "stdio":
            return "stdio"
        if t:
            raise ValueError(f"Unsupported MCP transport {self.transport!r} (expected 'http' or 'stdio').")
        if (self.url or "").strip():
            return "http"
        if (self.command or "").strip():
            return "stdio"
        return ""


@dataclass
class AcpBridgeConfig:
    backend: str = "agy"  # "agy" (Antigravity CLI), "dsh" (DeepSeek Harness ACP), or "codex" (Codex App Server)
    agy_bin: str = "agy"
    agy_plugin_sync: bool = True  # Sync global ~/.gemini/config/plugins/mochipaw on startup/update (disable on secondary instances)
    dsh_bin: str = "dsh"
    dsh_profile: str = "acp"
    dsh_patch: str = ""  # Optional extra Cordis YAML patch file for DSH (--patch)
    codex_bin: str = "codex"
    codex_sandbox: str = "workspace-write"  # "read-only" | "workspace-write" | "danger-full-access"
    codex_approval_policy: str = "never"  # "never" | "on-request" | "on-failure" | "untrusted"
    protocol: str = "acp"  # "acp" (live mid-turn steering + hot model switch)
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
    auto_compact_notify: bool = False
    mcp_enabled: bool = True
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 8765
    mcp_path: str = "/mcp"
    mcp_token: str = ""
    external_mcp_servers: dict[str, ExternalMCPServerConfig] = field(default_factory=dict)
    reverse_wakeup_enabled: bool = True
    max_auto_callbacks: int = 8
    sessions_file: str = r"data\acp_sessions.json"
    persona_common: str = ""  # Optional shared prompt file appended to every active persona (e.g. "personas/common.md")
    personas: dict[str, str] = field(default_factory=dict)  # e.g. {"gemini": "personas/gemini.md", "claude": "personas/claude.md"}


AgyBridgeConfig = AcpBridgeConfig


@dataclass
class RuntimeConfig:
    data_dir: str = "data"
    state_dir: str = ""  # optional host-private runtime metadata dir (managed_pids, restart_notice); defaults to data_dir
    shared_dir: str = ""  # optional shared handoff directory across bots (e.g. data\shared)
    screenshot_dir: str = r"data\screenshots"
    log_level: str = "INFO"
    vision_max_width: int = 1280
    vision_jpeg_quality: int = 75
    cleanup_enabled: bool = True
    inbound_retention_days: int = 30
    inbound_max_mb: int = 1024
    screenshot_retention_days: int = 3
    screenshot_failure_retention_days: int = 14
    screenshot_max_mb: int = 512
    log_retention_days: int = 14
    log_max_mb: int = 200

    def effective_state_dir(self) -> Path:
        raw = (self.state_dir or "").strip()
        return Path(raw) if raw else Path(self.data_dir)


@dataclass
class PluginsConfig:
    modules: list[str] = field(default_factory=list)
    disabled: list[str] = field(default_factory=list)


@dataclass
class RoomConfig:
    enabled: bool = False
    hub_url: str = "http://127.0.0.1:8770"
    token: str = ""
    member_id: str = ""
    display_name: str = ""
    role: str = "member"  # "lead" | "member"
    aliases: list[str] = field(default_factory=list)
    default_room_id: str = "default"
    group_bindings: dict[str, str] = field(default_factory=dict)  # group_openid -> room_id
    relay_mode: str = "summary"  # "summary" | "relay" | "off"
    allow_active_fallback: bool = False
    context_max_bytes: int = 12288
    coalesce_window_ms: int = 450
    member_reply_probability: float = 0.5
    max_delegation_rounds: int = 3
    max_delegation_hard_cap: int = 12
    max_discussion_rounds: int = 8
    max_discussion_hard_cap: int = 16
    discussion_member_timeout_seconds: float = 180.0
    max_peer_hops: int = 6
    max_peer_hops_hard_cap: int = 12
    max_peer_mentions_per_member: int = 2
    election_enabled: bool = False
    election_interval_hours: float = 168.0
    election_allow_self_vote: bool = False
    data_dir: str = r"data\rooms"
    host: str = "127.0.0.1"
    port: int = 8770


@dataclass
class GameHubConfig:
    """Shared single-instance local Game Execution MCP & control hub (mirrors RoomConfig)."""

    enabled: bool = False  # Bot-side: mount & coordinate with standalone single-instance GameHub
    url: str = "http://127.0.0.1:8780/mcp"  # Full MCP endpoint URL for bots to connect to
    host: str = "127.0.0.1"  # Server-side listen host for `mochipaw game`
    port: int = 8780  # Server-side listen port for `mochipaw game`
    path: str = "/mcp"  # Server-side MCP HTTP path
    token: str = ""  # Optional shared Bearer token (env fallback: MOCHIPAW_GAME_TOKEN)
    server_name: str = "games"  # Mounted MCP server name in AGY / Codex / DSH (never "mochipaw")
    caller_id: str = ""  # Bot caller identity (defaults to room.member_id or acp_bridge.backend)
    screenshot_dir: str = ""  # Optional shared screenshot dir hint for read_file / qq_send_image permissions
    startup_timeout_sec: int = 30
    tool_timeout_sec: int = 180


@dataclass(init=False)
class AppConfig:
    qq_official: QQOfficialConfig = field(default_factory=QQOfficialConfig)
    acp_bridge: AcpBridgeConfig = field(default_factory=AcpBridgeConfig)
    emulator: EmulatorConfig = field(default_factory=EmulatorConfig)
    arknights: ArknightsConfig = field(default_factory=ArknightsConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    plugins: PluginsConfig = field(default_factory=PluginsConfig)
    room: RoomConfig = field(default_factory=RoomConfig)
    game_hub: GameHubConfig = field(default_factory=GameHubConfig)

    def __init__(
        self,
        qq_official: QQOfficialConfig | None = None,
        acp_bridge: AcpBridgeConfig | None = None,
        emulator: EmulatorConfig | None = None,
        arknights: ArknightsConfig | None = None,
        runtime: RuntimeConfig | None = None,
        plugins: PluginsConfig | None = None,
        room: RoomConfig | None = None,
        game_hub: GameHubConfig | None = None,
        *,
        agy_bridge: AcpBridgeConfig | None = None,
    ) -> None:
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
        self.plugins = plugins if plugins is not None else PluginsConfig()
        self.room = room if room is not None else RoomConfig()
        self.game_hub = game_hub if game_hub is not None else GameHubConfig()

    def effective_game_hub_caller_id(self) -> str:
        raw = (
            self.game_hub.caller_id
            or self.room.member_id
            or self.acp_bridge.backend
            or "bot"
        )
        return str(raw).strip() or "bot"

    def effective_external_mcp_servers(self) -> dict[str, ExternalMCPServerConfig]:
        """Return configured external MCP servers merged with auto-mounted GameHub when enabled."""
        merged = dict(self.acp_bridge.external_mcp_servers or {})
        gh = self.game_hub
        if gh.enabled and (gh.url or "").strip():
            srv_name = validate_mcp_server_name(gh.server_name or "games")
            if srv_name not in merged:
                caller_id = self.effective_game_hub_caller_id()
                tok = (gh.token or os.environ.get("MOCHIPAW_GAME_TOKEN", "")).strip()
                merged[srv_name] = ExternalMCPServerConfig(
                    enabled=True,
                    transport="http",
                    url=gh.url.strip(),
                    bearer_token=tok,
                    headers={"X-MochiPaw-Caller": caller_id},
                    startup_timeout_sec=max(1, int(gh.startup_timeout_sec or 30)),
                    tool_timeout_sec=max(5, int(gh.tool_timeout_sec or 180)),
                )
        return merged

    @property
    def agy_bridge(self) -> AcpBridgeConfig:
        return self.acp_bridge

    @agy_bridge.setter
    def agy_bridge(self, value: AcpBridgeConfig) -> None:
        self.acp_bridge = value

    def ensure_directories(self) -> None:
        Path(self.runtime.data_dir).mkdir(parents=True, exist_ok=True)
        if (self.runtime.state_dir or "").strip():
            Path(self.runtime.state_dir).mkdir(parents=True, exist_ok=True)
        if (self.runtime.shared_dir or "").strip():
            Path(self.runtime.shared_dir).mkdir(parents=True, exist_ok=True)
        Path(self.runtime.screenshot_dir).mkdir(parents=True, exist_ok=True)
        disabled = {n.strip().lower() for n in (self.plugins.disabled or []) if str(n).strip()}
        if self.arknights.enabled and "arknights" not in disabled:
            Path(self.arknights.copilot_cache_dir).mkdir(parents=True, exist_ok=True)
            Path(self.arknights.gamedata_dir).mkdir(parents=True, exist_ok=True)
            if (self.arknights.maa_update_dir or "").strip():
                Path(self.arknights.maa_update_dir).mkdir(parents=True, exist_ok=True)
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
    path = Path(config_path)
    if dotenv_path is not None:
        load_dotenv(dotenv_path)
        if str(dotenv_path) == ".env":
            sibling_env = path.parent / ".env"
            try:
                if sibling_env.is_file() and sibling_env.resolve() != Path(".env").resolve():
                    load_dotenv(sibling_env)
            except OSError:
                pass

    if not path.is_file():
        raise FileNotFoundError(
            f"Configuration file not found: {path}. Copy config.example.yaml to config.yaml first."
        )

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    expanded = _expand_env(raw)

    qq_raw = dict(expanded.get("qq_official") or {})
    for list_key in (
        "allowed_openids",
        "allowed_group_openids",
        "allowed_group_member_openids",
        "allowed_group_admin_openids",
        "inbound_allowed_extensions",
        "outbound_allowed_roots",
    ):
        if list_key in qq_raw:
            qq_raw[list_key] = [str(x).strip() for x in (qq_raw[list_key] or []) if str(x).strip()]
    for bool_key in ("group_enabled", "group_require_mention", "group_allow_active_fallback"):
        if bool_key in qq_raw and qq_raw[bool_key] is not None:
            qq_raw[bool_key] = _parse_bool(qq_raw[bool_key])
    for int_key in (
        "passive_reply_window_seconds",
        "group_passive_reply_window_seconds",
        "inbound_max_file_bytes",
        "outbound_max_file_bytes",
    ):
        if int_key in qq_raw and qq_raw[int_key] is not None:
            qq_raw[int_key] = int(qq_raw[int_key])
    if "app_id" in qq_raw and qq_raw["app_id"] is not None:
        qq_raw["app_id"] = str(qq_raw["app_id"]).strip()
    if "client_secret" in qq_raw and qq_raw["client_secret"] is not None:
        qq_raw["client_secret"] = str(qq_raw["client_secret"]).strip()
    raw_c2c_alias = qq_raw.pop("c2c_user_names", None)
    raw_user_names = qq_raw.get("user_names")
    merged_user_names: dict[str, str] = {}
    for src_map in (raw_c2c_alias, raw_user_names):
        if isinstance(src_map, dict):
            for k, v in src_map.items():
                sk = str(k).strip()
                sv = str(v).strip()
                if sk and sv:
                    merged_user_names[sk] = sv
    if merged_user_names or "user_names" in qq_raw or raw_c2c_alias is not None:
        qq_raw["user_names"] = merged_user_names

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
        "persona_common",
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

    for bool_key in ("agy_plugin_sync", "mcp_enabled", "auto_compact_enabled", "auto_compact_notify"):
        if bool_key in bridge_raw and bridge_raw[bool_key] is not None:
            bridge_raw[bool_key] = _parse_bool(bridge_raw[bool_key])

    raw_mcp_alias = bridge_raw.pop("mcp_servers", None)
    raw_mcp_explicit = bridge_raw.get("external_mcp_servers")
    merged_ext_mcp: dict[str, Any] = {}
    if isinstance(raw_mcp_alias, dict):
        merged_ext_mcp.update(raw_mcp_alias)
    if isinstance(raw_mcp_explicit, dict):
        merged_ext_mcp.update(raw_mcp_explicit)
    if merged_ext_mcp:
        parsed_ext: dict[str, ExternalMCPServerConfig] = {}
        for raw_name, raw_spec in merged_ext_mcp.items():
            name = validate_mcp_server_name(str(raw_name))
            if not isinstance(raw_spec, dict):
                raise ValueError(f"External MCP server {name!r} configuration must be a mapping.")
            spec = dict(raw_spec)
            srv = ExternalMCPServerConfig(
                enabled=_parse_bool(spec.get("enabled"), default=True),
                transport=str(spec.get("transport") or "").strip(),
                url=str(spec.get("url") or "").strip(),
                headers={
                    str(k).strip(): str(v)
                    for k, v in (spec.get("headers") or {}).items()
                    if str(k).strip()
                }
                if isinstance(spec.get("headers"), dict)
                else {},
                bearer_token=str(spec.get("bearer_token") or "").strip(),
                command=str(spec.get("command") or "").strip(),
                args=[str(x) for x in (spec.get("args") or [])] if isinstance(spec.get("args"), list) else [],
                env={
                    str(k).strip(): str(v)
                    for k, v in (spec.get("env") or {}).items()
                    if str(k).strip()
                }
                if isinstance(spec.get("env"), dict)
                else {},
                cwd=str(spec.get("cwd") or "").strip(),
                startup_timeout_sec=max(1, int(spec.get("startup_timeout_sec") or 30)),
                tool_timeout_sec=max(1, int(spec.get("tool_timeout_sec") or 120)),
            )
            eff_transport = srv.effective_transport()
            if srv.enabled:
                if eff_transport == "http" and not srv.url:
                    raise ValueError(f"External HTTP MCP server {name!r} requires a non-empty 'url'.")
                if eff_transport == "stdio" and not srv.command:
                    raise ValueError(f"External stdio MCP server {name!r} requires a non-empty 'command'.")
                if not eff_transport:
                    raise ValueError(f"External MCP server {name!r} requires 'url' (http) or 'command' (stdio).")
            parsed_ext[name] = srv
        bridge_raw["external_mcp_servers"] = parsed_ext
    elif "external_mcp_servers" in bridge_raw and not isinstance(raw_mcp_explicit, dict):
        bridge_raw["external_mcp_servers"] = {}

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
    for str_key in (
        "scheduled_task_name",
        "skland_cred",
        "skland_sign_token",
        "skland_hg_token",
        "skland_uid",
        "skland_channel",
        "default_uploader_id",
        "copilot_cache_dir",
        "maa_update_dir",
        "gamedata_dir",
        "plans_file",
        "depot_cache_file",
    ):
        if str_key in ark_raw and ark_raw[str_key] is not None:
            ark_raw[str_key] = str(ark_raw[str_key]).strip()

    runtime_raw = dict(expanded.get("runtime") or {})
    for str_key in ("data_dir", "state_dir", "shared_dir", "screenshot_dir", "log_level"):
        if str_key in runtime_raw and runtime_raw[str_key] is not None:
            runtime_raw[str_key] = str(runtime_raw[str_key]).strip()
    if "cleanup_enabled" in runtime_raw and runtime_raw["cleanup_enabled"] is not None:
        runtime_raw["cleanup_enabled"] = _parse_bool(runtime_raw["cleanup_enabled"])
    for int_key in (
        "vision_max_width",
        "vision_jpeg_quality",
        "inbound_retention_days",
        "inbound_max_mb",
        "screenshot_retention_days",
        "screenshot_failure_retention_days",
        "screenshot_max_mb",
        "log_retention_days",
        "log_max_mb",
    ):
        if int_key in runtime_raw and runtime_raw[int_key] is not None:
            runtime_raw[int_key] = int(runtime_raw[int_key])
    legacy_llm_raw = expanded.get("llm")
    if isinstance(legacy_llm_raw, dict):
        if "vision_max_width" not in runtime_raw and legacy_llm_raw.get("vision_max_width") is not None:
            runtime_raw["vision_max_width"] = int(legacy_llm_raw["vision_max_width"])
        if "vision_jpeg_quality" not in runtime_raw and legacy_llm_raw.get("vision_jpeg_quality") is not None:
            runtime_raw["vision_jpeg_quality"] = int(legacy_llm_raw["vision_jpeg_quality"])

    plugins_raw = dict(expanded.get("plugins") or {})
    for list_key in ("modules", "disabled"):
        if list_key in plugins_raw:
            plugins_raw[list_key] = [str(x).strip() for x in (plugins_raw[list_key] or []) if str(x).strip()]

    room_raw = dict(expanded.get("room") or {})
    for bool_key in ("enabled", "allow_active_fallback", "election_enabled", "election_allow_self_vote"):
        if bool_key in room_raw and room_raw[bool_key] is not None:
            room_raw[bool_key] = _parse_bool(room_raw[bool_key])
    for str_key in ("hub_url", "token", "member_id", "display_name", "role", "default_room_id", "relay_mode", "data_dir", "host"):
        if str_key in room_raw and room_raw[str_key] is not None:
            room_raw[str_key] = str(room_raw[str_key]).strip()
    if "role" in room_raw:
        role_val = (room_raw["role"] or "member").strip().lower() or "member"
        if role_val not in ("lead", "member"):
            raise ValueError(f"Unsupported room.role: {role_val!r} (expected 'lead' or 'member').")
        room_raw["role"] = role_val
    if "relay_mode" in room_raw:
        rm_val = (room_raw["relay_mode"] or "summary").strip().lower() or "summary"
        if rm_val not in ("summary", "relay", "off"):
            raise ValueError(f"Unsupported room.relay_mode: {rm_val!r} (expected 'summary', 'relay', or 'off').")
        room_raw["relay_mode"] = rm_val
    if "aliases" in room_raw:
        room_raw["aliases"] = [str(x).strip() for x in (room_raw["aliases"] or []) if str(x).strip()]
    if "group_bindings" in room_raw:
        if isinstance(room_raw["group_bindings"], dict):
            room_raw["group_bindings"] = {
                str(k).strip(): str(v).strip()
                for k, v in room_raw["group_bindings"].items()
                if str(k).strip() and str(v).strip()
            }
        else:
            room_raw["group_bindings"] = {}
    for int_key in (
        "context_max_bytes",
        "coalesce_window_ms",
        "max_delegation_rounds",
        "max_delegation_hard_cap",
        "max_discussion_rounds",
        "max_discussion_hard_cap",
        "max_peer_hops",
        "max_peer_hops_hard_cap",
        "max_peer_mentions_per_member",
        "port",
    ):
        if int_key in room_raw and room_raw[int_key] is not None:
            room_raw[int_key] = int(room_raw[int_key])
    if "member_reply_probability" in room_raw and room_raw["member_reply_probability"] is not None:
        prob = float(room_raw["member_reply_probability"])
        if not (0.0 <= prob <= 1.0):
            raise ValueError(f"room.member_reply_probability must be between 0.0 and 1.0, got {prob!r}.")
        room_raw["member_reply_probability"] = prob
    if "election_interval_hours" in room_raw and room_raw["election_interval_hours"] is not None:
        hrs = float(room_raw["election_interval_hours"])
        if hrs < 0.0:
            raise ValueError(f"room.election_interval_hours must be >= 0, got {hrs!r}.")
        room_raw["election_interval_hours"] = hrs
    if "discussion_member_timeout_seconds" in room_raw and room_raw["discussion_member_timeout_seconds"] is not None:
        d_to = float(room_raw["discussion_member_timeout_seconds"])
        if d_to < 0.0:
            raise ValueError(f"room.discussion_member_timeout_seconds must be >= 0, got {d_to!r}.")
        room_raw["discussion_member_timeout_seconds"] = d_to

    game_hub_raw = dict(expanded.get("game_hub") or {})
    if "enabled" in game_hub_raw and game_hub_raw["enabled"] is not None:
        game_hub_raw["enabled"] = _parse_bool(game_hub_raw["enabled"])
    for str_key in ("url", "host", "path", "token", "server_name", "caller_id", "screenshot_dir"):
        if str_key in game_hub_raw and game_hub_raw[str_key] is not None:
            game_hub_raw[str_key] = str(game_hub_raw[str_key]).strip()
    if "server_name" in game_hub_raw and game_hub_raw["server_name"]:
        game_hub_raw["server_name"] = validate_mcp_server_name(game_hub_raw["server_name"])
    for int_key in ("port", "startup_timeout_sec", "tool_timeout_sec"):
        if int_key in game_hub_raw and game_hub_raw[int_key] is not None:
            game_hub_raw[int_key] = int(game_hub_raw[int_key])

    cfg = AppConfig(
        qq_official=_construct(QQOfficialConfig, qq_raw),
        acp_bridge=_construct(AcpBridgeConfig, bridge_raw),
        emulator=_construct(EmulatorConfig, expanded.get("emulator")),
        arknights=_construct(ArknightsConfig, ark_raw),
        runtime=_construct(RuntimeConfig, runtime_raw),
        plugins=_construct(PluginsConfig, plugins_raw),
        room=_construct(RoomConfig, room_raw),
        game_hub=_construct(GameHubConfig, game_hub_raw),
    )
    return cfg
