from __future__ import annotations

import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_TRANSCRIPT_TAIL_BYTES = 262_144


def infer_agy_context_window(model_slug: str = "", *, default_window: int = 512_000) -> int:
    """Infer AGY model context window size from its slug."""
    low = (model_slug or "").strip().lower()
    if "claude" in low:
        return 200_000
    if "gemini-2" in low or "gemini-3" in low:
        return 1_000_000
    return default_window


def _safe_nonneg_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        num = int(val)
        return num if num >= 0 else None
    if isinstance(val, str):
        s = val.strip()
        if s.isdigit():
            return int(s)
    return None


def _default_agy_brain_roots() -> list[Path]:
    roots: list[Path] = []
    custom_root = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
    if custom_root:
        roots.append(Path(custom_root) / "brain")
    home = Path.home()
    for rel in (".gemini/antigravity-cli/brain", ".gemini/antigravity/brain"):
        cand = home / rel
        if cand not in roots:
            roots.append(cand)
    return roots


def read_agy_transcript_context_usage(
    conversation_id: str,
    *,
    brain_roots: list[Path] | None = None,
    default_window: int = 512_000,
) -> tuple[int, int] | None:
    """Read ground-truth context usage `(used_tokens, window_tokens)` from AGY's transcript tail."""
    cid = (conversation_id or "").strip()
    if not cid or "/" in cid or "\\" in cid or ".." in cid:
        return None

    roots = list(brain_roots) if brain_roots is not None else _default_agy_brain_roots()
    transcript_path: Path | None = None
    for root in roots:
        cand = Path(root) / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if cand.is_file():
            transcript_path = cand
            break
    if transcript_path is None:
        return None

    try:
        file_size = transcript_path.stat().st_size
        if file_size <= 0:
            return None
        with transcript_path.open("rb") as fh:
            if file_size > _TRANSCRIPT_TAIL_BYTES:
                fh.seek(file_size - _TRANSCRIPT_TAIL_BYTES)
                chunk = fh.read(_TRANSCRIPT_TAIL_BYTES)
                nl = chunk.find(b"\n")
                chunk = chunk[nl + 1 :] if nl >= 0 else b""
            else:
                chunk = fh.read()
    except OSError as exc:
        logger.debug("Failed reading AGY transcript %s: %s", transcript_path, exc)
        return None

    for raw_line in reversed(chunk.decode("utf-8", errors="replace").splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        stype = str(obj.get("type") or "").strip().upper()
        model_slug = str(obj.get("model") or "").strip()
        window = infer_agy_context_window(model_slug, default_window=default_window)

        if stype == "CHECKPOINT":
            out_tok = _safe_nonneg_int(obj.get("output_tokens"))
            return (out_tok if out_tok is not None else 0, window)

        if stype == "PLANNER_RESPONSE":
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            in_tok = _safe_nonneg_int(obj.get("input_tokens"))
            if in_tok is None:
                in_tok = _safe_nonneg_int(usage.get("input_tokens") or usage.get("inputTokens"))
            cache_tok = _safe_nonneg_int(obj.get("cache_read_tokens"))
            if cache_tok is None:
                cache_tok = _safe_nonneg_int(usage.get("cache_read_tokens") or usage.get("cacheReadTokens"))
            total = (in_tok or 0) + (cache_tok or 0)
            if total > 0:
                return (total, window)

    return None


def parse_agy_models_output(text: str) -> list[tuple[str, str]]:
    """Parse `agy models` stdout lines (`<slug>\\t<display_name>`) into ordered (slug, display_name) pairs."""
    models: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("fetching ") or line.lower().startswith("available "):
            continue
        if "\t" in line:
            slug, display = line.split("\t", 1)
        else:
            parts = line.split(None, 1)
            if not parts:
                continue
            slug = parts[0]
            display = parts[1] if len(parts) > 1 else slug
        slug = slug.strip()
        display = display.strip() or slug
        if not slug or " " in slug or slug.startswith("[") or ":" in slug:
            continue
        if slug not in seen:
            seen.add(slug)
            models.append((slug, display))
    return models


def resolve_agy_binary(configured: str = "agy") -> str:
    """Resolve the `agy` CLI executable path across PATH and Windows default install directory."""
    raw = (configured or "agy").strip()
    if raw and Path(raw).is_file():
        return str(Path(raw).resolve())

    found = shutil.which(raw)
    if found:
        return found

    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        if local_app_data:
            for name in ("agy.exe", "agy.cmd", "agy.bat"):
                cand = Path(local_app_data) / "agy" / "bin" / name
                if cand.is_file():
                    return str(cand)
        user_profile = os.environ.get("USERPROFILE", "")
        if user_profile:
            for name in ("agy.exe", "agy.cmd"):
                cand = Path(user_profile) / ".local" / "bin" / name
                if cand.is_file():
                    return str(cand)
    else:
        cand = Path.home() / ".local" / "bin" / "agy"
        if cand.is_file():
            return str(cand)

    return raw


def resolve_dsh_base_command(configured: str = "dsh") -> list[str]:
    """Resolve base `dsh` launch argv without profile/patch flags.

    On Windows, resolves npm `.cmd` shims directly to `[node.exe, bin.js]` when available
    so stdin EOF shutdown, stdout JSON-RPC piping, and PID termination act directly on Node.js
    without a `cmd.exe` wrapper.
    """
    raw = (configured or "dsh").strip() or "dsh"
    resolved = ""
    if Path(raw).is_file():
        resolved = str(Path(raw).resolve())
    else:
        found = shutil.which(raw)
        if found and not (os.name == "nt" and found.lower().endswith(".ps1")):
            resolved = found
        elif os.name == "nt":
            appdata = os.environ.get("APPDATA", "")
            if appdata:
                for name in ("dsh.cmd", "dsh.exe", "dsh.bat"):
                    cand = Path(appdata) / "npm" / name
                    if cand.is_file():
                        resolved = str(cand)
                        break
        if not resolved and found:
            resolved = found

    if not resolved:
        resolved = raw

    resolved_path = Path(resolved)
    if os.name == "nt" and resolved_path.suffix.lower() in (".cmd", ".bat"):
        bin_js = resolved_path.parent / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js"
        sibling_node = resolved_path.parent / "node.exe"
        node_exe = str(sibling_node) if sibling_node.is_file() else (shutil.which("node") or "")
        if bin_js.is_file() and node_exe:
            return [node_exe, str(bin_js)]
        return ["cmd.exe", "/c", resolved]
    return [resolved]


def resolve_dsh_command(
    configured: str = "dsh",
    *,
    profile: str = "acp",
    extra_patches: list[str] | None = None,
) -> list[str]:
    """Resolve the `dsh` CLI launch argv for `dsh --profile <profile> [--patch ...]`."""
    cmd = [*resolve_dsh_base_command(configured), "--profile", (profile or "acp").strip() or "acp"]
    for patch in extra_patches or []:
        p = str(patch or "").strip()
        if p:
            cmd.extend(["--patch", p])
    return cmd
