from __future__ import annotations

import io
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from PIL import Image

# Inbound attachment download allowlist & safety bounds
DEFAULT_INBOUND_MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MB

# Outbound rich-media file sending (QQ OpenAPI v2 file_type=4)
QQ_FILE_TYPE_FILE = 4
DEFAULT_OUTBOUND_MAX_FILE_BYTES = 50 * 1024 * 1024  # 50 MB
QQ_DIRECT_UPLOAD_MAX_BYTES = 5 * 1024 * 1024  # base64 file_data path limit
QQ_MD5_10M_BYTES = 10002432  # `md5_10m` covers only the first 10002432 bytes
QQ_UPLOAD_ATTEMPTS = 3
QQ_RETRYABLE_UPLOAD_CODES: tuple[str, ...] = ("40093001", "850027")

_SENSITIVE_DIR_NAMES: frozenset[str] = frozenset({".ssh", ".git", ".gnupg", ".aws", ".azure", ".kube"})
_SENSITIVE_FILE_NAMES: frozenset[str] = frozenset({
    "config.yaml",
    "config.yml",
    "acp_sessions.json",
    "agy_sessions.json",
    "managed_pids.json",
    "restart_notice.json",
    "known_hosts",
    "authorized_keys",
    "administrators_authorized_keys",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
})
_SENSITIVE_SUFFIXES: frozenset[str] = frozenset({".pem", ".key", ".p12", ".pfx", ".kdbx", ".ppk", ".keystore", ".jks"})
_SENSITIVE_NAME_PREFIXES: tuple[str, ...] = (".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")
_SENSITIVE_NAME_KEYWORDS: tuple[str, ...] = ("credential", "secret", "private_key", "privatekey")

IMAGE_EXTENSIONS: frozenset[str] = frozenset({
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
})
DEFAULT_ALLOWED_FILE_EXTENSIONS: frozenset[str] = frozenset({
    ".json",
    ".jsonc",
    ".txt",
    ".md",
    ".markdown",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
    ".csv",
    ".tsv",
    ".log",
    ".xml",
    ".pdf",
    ".zip",
})
IMAGE_MIME_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
}
FILE_MIME_TO_EXT: dict[str, str] = {
    "application/json": ".json",
    "text/json": ".json",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/x-markdown": ".md",
    "application/yaml": ".yaml",
    "application/x-yaml": ".yaml",
    "text/yaml": ".yaml",
    "text/x-yaml": ".yaml",
    "application/toml": ".toml",
    "text/toml": ".toml",
    "text/csv": ".csv",
    "text/tab-separated-values": ".tsv",
    "application/xml": ".xml",
    "text/xml": ".xml",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "application/x-zip-compressed": ".zip",
}
_GENERIC_CONTENT_TYPES: frozenset[str] = frozenset({
    "",
    "file",
    "application/octet-stream",
    "binary/octet-stream",
})
_WINDOWS_RESERVED_STEMS: frozenset[str] = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]+')
_VALID_EXT_RE = re.compile(r"^\.[a-z0-9]{1,12}$")


@dataclass
class InboundAttachment:
    path: str
    kind: str  # "image" | "file"
    filename: str
    content_type: str = ""
    size_bytes: int = 0


class OutboundFileError(ValueError):
    """Raised when a local file is not allowed to be sent to QQ (missing, oversized, sensitive, or outside roots)."""


def normalize_content_type(raw_ctype: str) -> str:
    return (raw_ctype or "").split(";", 1)[0].strip().lower()


def format_file_size(size_bytes: int) -> str:
    size = max(0, int(size_bytes))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.2f} MB"


def extract_content_disposition_filename(header_value: str) -> str:
    """Extract filename from HTTP Content-Disposition (supports RFC 5987 filename* and filename)."""
    raw = (header_value or "").strip()
    if not raw:
        return ""
    m_star = re.search(r"filename\*\s*=\s*(?:utf-8|UTF-8)''([^;\r\n]+)", raw)
    if m_star:
        return unquote(m_star.group(1).strip().strip('"'))
    m_quoted = re.search(r'filename\s*=\s*"([^"]+)"', raw, flags=re.IGNORECASE)
    if m_quoted:
        return m_quoted.group(1).strip()
    m_bare = re.search(r"filename\s*=\s*([^;\r\n]+)", raw, flags=re.IGNORECASE)
    if m_bare:
        return m_bare.group(1).strip().strip("'\"")
    return ""


def sanitize_inbound_filename(raw_name: str, *, fallback_stem: str = "") -> tuple[str, str]:
    """Sanitize an untrusted inbound filename against path traversal and Windows reserved chars/names.

    Returns `(safe_stem, normalized_ext)` where `normalized_ext` is lowercased with leading dot or `""`.
    """
    text = (raw_name or "").replace("\x00", "").strip()
    if not text:
        return fallback_stem, ""

    parts = [seg for seg in re.split(r"[/\\]+", text) if seg]
    leaf = parts[-1].strip() if parts else ""
    if not leaf or leaf in (".", ".."):
        return fallback_stem, ""

    cleaned = _INVALID_FILENAME_CHARS_RE.sub("_", leaf).strip()
    cleaned = cleaned.lstrip(".")
    if not cleaned:
        return fallback_stem, ""

    p = Path(cleaned)
    raw_ext = p.suffix.lower()
    if raw_ext and _VALID_EXT_RE.match(raw_ext):
        stem = p.stem
        ext = raw_ext
    else:
        stem = cleaned
        ext = ""

    stem = re.sub(r"\s+", " ", stem).strip(" .")
    stem = re.sub(r"_+", "_", stem).strip("_ .")
    if len(stem) > 80:
        stem = stem[:80].rstrip(" ._")
    if not stem:
        stem = fallback_stem
    if stem and stem.upper() in _WINDOWS_RESERVED_STEMS:
        stem = f"_{stem}"
    return stem, ext


def detect_image_magic(data: bytes) -> tuple[str, str] | None:
    """Detect real image `(extension, content_type)` from leading magic bytes, or None if unrecognized."""
    if not data:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if len(data) >= 14 and data[:2] == b"BM":
        return ".bmp", "image/bmp"
    return None


def classify_inbound_attachment(
    ext: str,
    content_type: str,
    allowed_file_exts: frozenset[str] = DEFAULT_ALLOWED_FILE_EXTENSIONS,
) -> tuple[str | None, str]:
    """Classify an inbound attachment as `('image', ext)`, `('file', ext)`, or `(None, ext)`.

    When an explicit file extension is present, it is always checked against the allowlists so
    disallowed executables/binaries cannot bypass validation via spoofed MIME types.
    """
    ctype = normalize_content_type(content_type)
    norm_ext = ext.lower() if ext else ""

    if norm_ext:
        if norm_ext in IMAGE_EXTENSIONS:
            return "image", norm_ext
        if norm_ext in allowed_file_exts:
            return "file", norm_ext
        return None, norm_ext

    if ctype in IMAGE_MIME_TO_EXT:
        return "image", IMAGE_MIME_TO_EXT[ctype]
    if ctype.startswith("image/"):
        return "image", ".jpg"
    if ctype in FILE_MIME_TO_EXT:
        inferred = FILE_MIME_TO_EXT[ctype]
        if inferred in allowed_file_exts:
            return "file", inferred
    return None, ""


def _is_loopback_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def is_sensitive_outbound_path(path: Path) -> bool:
    """Return True for credentials, private keys, env files and other secrets that must never leave the host."""
    name = path.name.lower()
    if any(part.lower() in _SENSITIVE_DIR_NAMES for part in path.parts[:-1]):
        return True
    if name in _SENSITIVE_FILE_NAMES:
        return True
    if path.suffix.lower() in _SENSITIVE_SUFFIXES:
        return True
    if any(name.startswith(prefix) for prefix in _SENSITIVE_NAME_PREFIXES):
        return True
    return any(kw in name for kw in _SENSITIVE_NAME_KEYWORDS)


def resolve_outbound_file(
    file_path: str | Path,
    allowed_roots: list[Path] | list[str],
    max_bytes: int = DEFAULT_OUTBOUND_MAX_FILE_BYTES,
) -> Path:
    """Validate a local file for outbound QQ sending and return its resolved absolute path."""
    raw = str(file_path or "").strip().strip('"')
    if not raw:
        raise OutboundFileError("未提供要发送的文件路径。")
    try:
        resolved = Path(raw).expanduser().resolve(strict=True)
    except (FileNotFoundError, OSError):
        raise OutboundFileError(f"文件不存在: {raw}") from None
    if not resolved.is_file():
        raise OutboundFileError(f"不是普通文件，无法发送: {resolved}")

    if is_sensitive_outbound_path(resolved):
        raise OutboundFileError(f"出于安全保护，禁止发送敏感文件（凭据/密钥/配置）: {resolved.name}")

    roots: list[Path] = []
    for r in allowed_roots or []:
        r_text = str(r or "").strip()
        if not r_text:
            continue
        try:
            roots.append(Path(r_text).expanduser().resolve())
        except OSError:
            continue
    if not roots:
        raise OutboundFileError("未配置允许外发文件的目录（qq_official.outbound_allowed_roots）。")
    if not any(resolved == root or resolved.is_relative_to(root) for root in roots):
        roots_str = "; ".join(str(r) for r in roots)
        raise OutboundFileError(f"文件不在允许外发的目录内（{roots_str}），已拦截: {resolved}")

    size = resolved.stat().st_size
    if size <= 0:
        raise OutboundFileError(f"文件为空，无法发送: {resolved.name}")
    limit = max(1024, int(max_bytes or DEFAULT_OUTBOUND_MAX_FILE_BYTES))
    if size > limit:
        raise OutboundFileError(
            f"文件过大（{format_file_size(size)}，上限 {format_file_size(limit)}），已拦截: {resolved.name}"
        )
    return resolved


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _split_text_chunks(text: str, max_len: int = 1800) -> list[str]:
    clean = text.strip()
    if not clean:
        return []
    if len(clean) <= max_len:
        return [clean]
    chunks: list[str] = []
    remaining = clean
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n", 0, max_len)
        if cut < max_len // 2:
            cut = max_len
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return [c for c in chunks if c]


def _ensure_qq_image_size(image_bytes: bytes, max_bytes: int = 4_200_000) -> tuple[bytes, str]:
    """Ensure image stays well under QQ Bot's 5MB base64 file_data limit."""
    if len(image_bytes) <= max_bytes:
        ext = "png" if image_bytes.startswith(b"\x89PNG") else "jpg"
        return image_bytes, ext
    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    for quality in (82, 70, 55):
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        out = buf.getvalue()
        if len(out) <= max_bytes:
            return out, "jpg"
    img.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=65, optimize=True)
    return buf.getvalue(), "jpg"
