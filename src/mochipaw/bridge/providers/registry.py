from __future__ import annotations

from mochipaw.bridge.providers.agy import AgyProvider
from mochipaw.bridge.providers.base import AgentProvider
from mochipaw.bridge.providers.codex import CodexProvider
from mochipaw.bridge.providers.dsh import DshProvider

_ORDERED_PROVIDERS: tuple[AgentProvider, ...] = (
    AgyProvider(),
    DshProvider(),
    CodexProvider(),
)

DEFAULT_BACKEND = "agy"
_PROVIDERS: dict[str, AgentProvider] = {p.id: p for p in _ORDERED_PROVIDERS}
_ALIASES: dict[str, str] = {alias.lower(): p.id for p in _ORDERED_PROVIDERS for alias in (p.id, *p.aliases)}

SUPPORTED_BACKENDS: tuple[str, ...] = tuple(_PROVIDERS.keys())
BACKEND_DISPLAY_NAMES: dict[str, str] = {p.id: p.display_name for p in _ORDERED_PROVIDERS}


def normalize_backend_name(raw: str) -> str:
    """Normalize a backend name or alias into its canonical ID (or '' for default/reset)."""
    val = (raw or "").strip().lower()
    if val in ("", "default", "reset", "auto", "默认"):
        return ""
    canonical = _ALIASES.get(val)
    if canonical is not None:
        return canonical
    raise ValueError(f"Unsupported agent backend: {raw!r}")


def get_provider(backend: str) -> AgentProvider:
    """Return the registered provider for `backend`, raising KeyError if unknown."""
    key = (backend or "").strip().lower()
    if key not in _PROVIDERS:
        raise KeyError(f"Unknown agent backend: {backend!r}")
    return _PROVIDERS[key]


def resolve_provider(backend: str | None = None) -> AgentProvider:
    """Return the registered provider for `backend`, falling back to DEFAULT_BACKEND."""
    key = (backend or "").strip().lower()
    return _PROVIDERS.get(key, _PROVIDERS[DEFAULT_BACKEND])


def list_providers() -> list[AgentProvider]:
    return list(_ORDERED_PROVIDERS)
