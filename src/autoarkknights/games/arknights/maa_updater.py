from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import re
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from autoarkknights.games.emulator.mumu import is_windows_process_running

logger = logging.getLogger(__name__)

DEFAULT_MAA_RELEASES_API = "https://api.github.com/repos/MaaAssistantArknights/MaaAssistantArknights/releases"
DEFAULT_RESOURCE_VERSION_URL = "https://raw.githubusercontent.com/MaaAssistantArknights/MaaResource/main/resource/version.json"
DEFAULT_RESOURCE_ZIP_URL = "https://github.com/MaaAssistantArknights/MaaResource/archive/refs/heads/main.zip"

# Directories inside D:\MAA that MUST be preserved during binary/full updates
# (config holds gui.new.json; adb holds running adb.exe server; debug/data/achievement hold user logs & records)
_PROTECTED_TOP_DIRS = frozenset({"config", "debug", "data", "achievement", "adb"})

_SEMVER_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:[-.]?(alpha|beta|rc)[.-]?(\d*))?", re.IGNORECASE)
_WIN_X64_ASSET_RE = re.compile(r"^MAA-.*-win-x64\.zip$", re.IGNORECASE)


def parse_maa_version(ver: str) -> tuple[int, int, int, int, int]:
    """Parse MAA version string like 'v6.23.2' or 'v6.24.0-beta.1' into a comparable tuple."""
    m = _SEMVER_RE.search(ver or "")
    if not m:
        return (0, 0, 0, 0, 0)
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre_tag = (m.group(4) or "").lower()
    pre_num = int(m.group(5)) if m.group(5) else 0
    if not pre_tag:
        stage_rank = 3  # stable > rc > beta > alpha
    elif pre_tag == "rc":
        stage_rank = 2
    elif pre_tag == "beta":
        stage_rank = 1
    else:
        stage_rank = 0
    return (major, minor, patch, stage_rank, pre_num)


def read_windows_exe_version(exe_path: Path) -> str:
    """Read PE FileVersion (e.g. '6.23.2') on Windows using pure stdlib version.dll."""
    if os.name != "nt" or not exe_path.is_file():
        return ""
    try:
        version_dll = ctypes.windll.version
        path_str = str(exe_path)
        dummy = ctypes.c_uint32(0)
        size = version_dll.GetFileVersionInfoSizeW(path_str, ctypes.byref(dummy))
        if not size:
            return ""
        buf = ctypes.create_string_buffer(size)
        if not version_dll.GetFileVersionInfoW(path_str, 0, size, buf):
            return ""

        class _VSFixedFileInfo(ctypes.Structure):
            _fields_ = [
                ("dwSignature", ctypes.c_uint32),
                ("dwStrucVersion", ctypes.c_uint32),
                ("dwFileVersionMS", ctypes.c_uint32),
                ("dwFileVersionLS", ctypes.c_uint32),
                ("dwProductVersionMS", ctypes.c_uint32),
                ("dwProductVersionLS", ctypes.c_uint32),
                ("dwFileFlagsMask", ctypes.c_uint32),
                ("dwFileFlags", ctypes.c_uint32),
                ("dwFileOS", ctypes.c_uint32),
                ("dwFileType", ctypes.c_uint32),
                ("dwFileSubtype", ctypes.c_uint32),
                ("dwFileDateMS", ctypes.c_uint32),
                ("dwFileDateLS", ctypes.c_uint32),
            ]

        ptr = ctypes.c_void_p()
        length = ctypes.c_uint32(0)
        if not version_dll.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(length)):
            return ""
        if not ptr.value:
            return ""
        info = _VSFixedFileInfo.from_address(ptr.value)
        major = (info.dwFileVersionMS >> 16) & 0xFFFF
        minor = info.dwFileVersionMS & 0xFFFF
        patch = (info.dwFileVersionLS >> 16) & 0xFFFF
        if major == 0 and minor == 0 and patch == 0:
            return ""
        return f"v{major}.{minor}.{patch}"
    except Exception as exc:
        logger.debug("Failed to read PE FileVersion from %s: %s", exe_path, exc)
        return ""


def is_file_locked(path: Path) -> bool:
    """Return True if an existing file cannot be opened for read/write (e.g. loaded Windows DLL)."""
    if not path.is_file():
        return False
    try:
        with open(path, "r+b"):
            return False
    except PermissionError:
        return True
    except OSError:
        return True


def _safe_copy_tree(
    src_root: Path,
    dst_root: Path,
    skip_top_dirs: frozenset[str] = frozenset(),
    skip_locked_files: bool = False,
) -> tuple[int, list[str]]:
    """Copy files from src_root into dst_root safely (preventing path traversal and skipping protected dirs)."""
    dst_resolved = dst_root.resolve()
    copied = 0
    skipped: list[str] = []

    for item in src_root.rglob("*"):
        if item.is_dir():
            continue
        rel = item.relative_to(src_root)
        if rel.parts and rel.parts[0].lower() in skip_top_dirs:
            continue
        target = (dst_resolved / rel).resolve()
        try:
            target.relative_to(dst_resolved)
        except ValueError:
            logger.warning("Skipping suspicious path outside target root: %s", rel)
            continue

        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(item, target)
            copied += 1
        except PermissionError as exc:
            if skip_locked_files:
                skipped.append(str(rel))
                logger.warning("Skipped locked file during update: %s (%s)", rel, exc)
            else:
                raise
    return copied, skipped


def _safe_extract_zip(zip_path: Path, extract_dir: Path) -> None:
    """Extract a zip archive while rejecting path traversal (Zip Slip) entries."""
    dest = extract_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            member_path = (dest / member.filename).resolve()
            try:
                member_path.relative_to(dest)
            except ValueError as exc:
                raise ValueError(f"Unsafe zip member path: {member.filename}") from exc
            zf.extract(member, dest)


@dataclass
class MaaLocalStatus:
    maa_dir: str
    binary_version: str
    resource_last_updated: str
    resource_activity: str
    resource_gacha: str
    maa_core_dll_locked: bool
    maa_gui_running: bool
    pending_full_update: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "maa_dir": self.maa_dir,
            "binary_version": self.binary_version or "unknown",
            "resource_last_updated": self.resource_last_updated or "unknown",
            "resource_activity": self.resource_activity or "unknown",
            "resource_gacha": self.resource_gacha or "",
            "maa_core_dll_locked": self.maa_core_dll_locked,
            "maa_gui_running": self.maa_gui_running,
            "pending_full_update": self.pending_full_update,
        }


class MaaUpdater:
    """Checks and applies official MAA resource hot-updates (MaaResource) and binary releases (MaaAssistantArknights)."""

    def __init__(
        self,
        maa_dir: str | Path,
        update_cache_dir: str | Path = "data/maa_updates",
        releases_api_url: str = DEFAULT_MAA_RELEASES_API,
        resource_version_url: str = DEFAULT_RESOURCE_VERSION_URL,
        resource_zip_url: str = DEFAULT_RESOURCE_ZIP_URL,
        http_client: httpx.AsyncClient | None = None,
        mock_mode: bool = False,
    ) -> None:
        self.maa_dir = Path(maa_dir)
        self.update_cache_dir = Path(update_cache_dir)
        self.releases_api_url = releases_api_url.rstrip("/")
        self.resource_version_url = resource_version_url
        self.resource_zip_url = resource_zip_url
        self._external_client = http_client
        self.mock_mode = mock_mode

    @property
    def _pending_zip_path(self) -> Path:
        return self.update_cache_dir / "pending_full.zip"

    @property
    def _pending_meta_path(self) -> Path:
        return self.update_cache_dir / "pending_full.json"

    def _read_resource_version(self) -> dict[str, Any]:
        for p in (
            self.maa_dir / "resource" / "version.json",
            self.maa_dir / "cache" / "resource" / "version.json",
        ):
            if p.is_file():
                try:
                    data = json.loads(p.read_text(encoding="utf-8-sig"))
                    if isinstance(data, dict):
                        return data
                except Exception as exc:
                    logger.warning("Failed to parse %s: %s", p, exc)
        return {}

    def _read_local_binary_version(self) -> str:
        # 1. Read Windows PE FileVersion from MAA.exe
        exe_ver = read_windows_exe_version(self.maa_dir / "MAA.exe")
        if exe_ver:
            return exe_ver
        # 2. Fallback marker file written by our own updater (also useful in tests / non-Windows)
        marker = self.maa_dir / ".maa_binary_version"
        if marker.is_file():
            return marker.read_text(encoding="utf-8").strip()
        return ""

    def get_local_status(self) -> MaaLocalStatus:
        res_ver = self._read_resource_version()
        act = res_ver.get("activity") if isinstance(res_ver.get("activity"), dict) else {}
        gacha = res_ver.get("gacha") if isinstance(res_ver.get("gacha"), dict) else {}
        pending_ver: str | None = None
        if self._pending_zip_path.is_file() and self._pending_meta_path.is_file():
            try:
                meta = json.loads(self._pending_meta_path.read_text(encoding="utf-8"))
                pending_ver = str(meta.get("version") or "staged")
            except Exception:
                pending_ver = "staged"

        return MaaLocalStatus(
            maa_dir=str(self.maa_dir),
            binary_version=self._read_local_binary_version(),
            resource_last_updated=str(res_ver.get("last_updated") or ""),
            resource_activity=str(act.get("name") or ""),
            resource_gacha=str(gacha.get("pool") or ""),
            maa_core_dll_locked=False if self.mock_mode else is_file_locked(self.maa_dir / "MaaCore.dll"),
            maa_gui_running=False if self.mock_mode else is_windows_process_running("MAA.exe"),
            pending_full_update=pending_ver,
        )

    async def _http_get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "AutoArkKnights-MaaUpdater",
        }
        if self._external_client is not None:
            resp = await self._external_client.get(url, params=params, headers=headers, timeout=25.0)
            resp.raise_for_status()
            return resp.json()
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
            resp = await client.get(url, params=params, headers=headers)
            resp.raise_for_status()
            return resp.json()

    async def _download_to_file(self, url: str, dest: Path) -> int:
        headers = {"User-Agent": "AutoArkKnights-MaaUpdater"}
        dest.parent.mkdir(parents=True, exist_ok=True)
        if self._external_client is not None:
            resp = await self._external_client.get(url, headers=headers, timeout=180.0)
            resp.raise_for_status()
            dest.write_bytes(resp.content)
            return len(resp.content)

        total = 0
        async with httpx.AsyncClient(timeout=300.0, follow_redirects=True) as client:
            async with client.stream("GET", url, headers=headers) as resp:
                resp.raise_for_status()
                with open(dest, "wb") as fh:
                    async for chunk in resp.aiter_bytes(chunk_size=131072):
                        fh.write(chunk)
                        total += len(chunk)
        return total

    async def _fetch_remote_release(self, channel: str = "stable") -> dict[str, Any]:
        ch = (channel or "stable").strip().lower()
        if ch == "stable":
            rel = await self._http_get_json(f"{self.releases_api_url}/latest")
            releases = [rel] if isinstance(rel, dict) else []
        else:
            raw = await self._http_get_json(self.releases_api_url, params={"per_page": 10})
            releases = raw if isinstance(raw, list) else []

        chosen: dict[str, Any] | None = None
        for rel in releases:
            if not isinstance(rel, dict) or rel.get("draft"):
                continue
            tag = str(rel.get("tag_name") or "")
            if ch == "beta" and "alpha" in tag.lower():
                continue
            chosen = rel
            break

        if not chosen:
            return {"version": "", "download_url": "", "asset_name": "", "published_at": ""}

        download_url = ""
        asset_name = ""
        for asset in chosen.get("assets") or []:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "")
            if _WIN_X64_ASSET_RE.match(name) and "debugsymbol" not in name.lower():
                asset_name = name
                download_url = str(asset.get("browser_download_url") or "")
                break

        return {
            "version": str(chosen.get("tag_name") or "").strip(),
            "prerelease": bool(chosen.get("prerelease", False)),
            "published_at": str(chosen.get("published_at") or ""),
            "asset_name": asset_name,
            "download_url": download_url,
        }

    async def _fetch_remote_resource_version(self) -> dict[str, Any]:
        data = await self._http_get_json(self.resource_version_url)
        if not isinstance(data, dict):
            return {}
        act = data.get("activity") if isinstance(data.get("activity"), dict) else {}
        gacha = data.get("gacha") if isinstance(data.get("gacha"), dict) else {}
        return {
            "last_updated": str(data.get("last_updated") or ""),
            "activity": str(act.get("name") or ""),
            "gacha": str(gacha.get("pool") or ""),
        }

    async def check_updates(self, channel: str = "stable") -> dict[str, Any]:
        local = self.get_local_status()
        if self.mock_mode and self._external_client is None:
            return {
                "mock_mode": True,
                "channel": channel,
                "local": local.to_dict(),
                "remote_binary": {"version": local.binary_version or "v6.23.2"},
                "remote_resource": {"last_updated": local.resource_last_updated, "activity": local.resource_activity},
                "binary_update_available": False,
                "resource_update_available": False,
            }

        rel_info: dict[str, Any] = {}
        res_info: dict[str, Any] = {}
        errors: list[str] = []

        try:
            rel_info = await self._fetch_remote_release(channel=channel)
        except Exception as exc:
            errors.append(f"release_check_failed: {exc}")

        try:
            res_info = await self._fetch_remote_resource_version()
        except Exception as exc:
            errors.append(f"resource_check_failed: {exc}")

        remote_ver = rel_info.get("version", "")
        binary_available = bool(
            remote_ver and parse_maa_version(remote_ver) > parse_maa_version(local.binary_version)
        )

        remote_res_ts = res_info.get("last_updated", "")
        local_res_ts = local.resource_last_updated
        resource_available = bool(
            remote_res_ts and (not local_res_ts or remote_res_ts > local_res_ts)
        )

        out: dict[str, Any] = {
            "channel": channel,
            "local": local.to_dict(),
            "remote_binary": rel_info,
            "remote_resource": res_info,
            "binary_update_available": binary_available,
            "resource_update_available": resource_available,
        }
        if errors:
            out["errors"] = errors
        return out

    def _apply_resource_zip_sync(self, zip_path: Path) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="maa_res_") as td:
            tmp_dir = Path(td)
            _safe_extract_zip(zip_path, tmp_dir)

            # Locate 'resource' directory (either at root or one level down like MaaResource-main/resource)
            res_src: Path | None = None
            cache_src: Path | None = None
            if (tmp_dir / "resource").is_dir():
                res_src = tmp_dir / "resource"
                if (tmp_dir / "cache").is_dir():
                    cache_src = tmp_dir / "cache"
            else:
                for child in tmp_dir.iterdir():
                    if child.is_dir() and (child / "resource").is_dir():
                        res_src = child / "resource"
                        if (child / "cache").is_dir():
                            cache_src = child / "cache"
                        break

            if res_src is None:
                raise ValueError("Downloaded resource archive does not contain a 'resource/' directory.")

            # Backup old version.json if present
            old_ver_file = self.maa_dir / "resource" / "version.json"
            if old_ver_file.is_file():
                shutil.copy2(old_ver_file, self.maa_dir / "resource" / "version.json.bak")

            res_dst = self.maa_dir / "resource"
            res_dst.mkdir(parents=True, exist_ok=True)
            res_count, _ = _safe_copy_tree(res_src, res_dst)

            cache_count = 0
            if cache_src is not None:
                cache_dst = self.maa_dir / "cache"
                cache_dst.mkdir(parents=True, exist_ok=True)
                cache_count, _ = _safe_copy_tree(cache_src, cache_dst)

            return {"resource_files_updated": res_count, "cache_files_updated": cache_count}

    def _apply_full_zip_sync(self, zip_path: Path, version_tag: str = "") -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="maa_full_") as td:
            tmp_dir = Path(td)
            _safe_extract_zip(zip_path, tmp_dir)

            # Locate root containing MaaCore.dll (root or single subfolder)
            pkg_root: Path | None = None
            if (tmp_dir / "MaaCore.dll").is_file() or (tmp_dir / "resource").is_dir():
                pkg_root = tmp_dir
            else:
                for child in tmp_dir.iterdir():
                    if child.is_dir() and ((child / "MaaCore.dll").is_file() or (child / "resource").is_dir()):
                        pkg_root = child
                        break

            if pkg_root is None:
                raise ValueError("Downloaded MAA package does not contain MaaCore.dll or resource/.")

            self.maa_dir.mkdir(parents=True, exist_ok=True)
            # Only copy adb/ if D:\MAA\adb does not exist yet
            skip_dirs = set(_PROTECTED_TOP_DIRS)
            if not (self.maa_dir / "adb").exists():
                skip_dirs.discard("adb")

            copied, skipped = _safe_copy_tree(
                pkg_root,
                self.maa_dir,
                skip_top_dirs=frozenset(skip_dirs),
                skip_locked_files=True,
            )
            if version_tag:
                (self.maa_dir / ".maa_binary_version").write_text(version_tag.strip(), encoding="utf-8")
            return {"files_updated": copied, "skipped_locked_files": skipped}

    def apply_pending_full_update(self) -> dict[str, Any] | None:
        """Apply a previously staged full MAA binary update on startup before MaaCore.dll is loaded."""
        if not self._pending_zip_path.is_file():
            return None
        if not self.mock_mode and is_windows_process_running("MAA.exe"):
            logger.warning("Pending MAA update deferred: MAA.exe is running.")
            return {"applied": False, "reason": "MAA.exe is running"}
        if not self.mock_mode and is_file_locked(self.maa_dir / "MaaCore.dll"):
            logger.warning("Pending MAA update deferred: MaaCore.dll is locked.")
            return {"applied": False, "reason": "MaaCore.dll is locked"}

        version_tag = ""
        if self._pending_meta_path.is_file():
            try:
                meta = json.loads(self._pending_meta_path.read_text(encoding="utf-8"))
                version_tag = str(meta.get("version") or "")
            except Exception:
                pass

        stats = self._apply_full_zip_sync(self._pending_zip_path, version_tag=version_tag)
        self._pending_zip_path.unlink(missing_ok=True)
        self._pending_meta_path.unlink(missing_ok=True)
        logger.info("Applied staged MAA full update %s (%d files).", version_tag, stats["files_updated"])
        return {"applied": True, "version": version_tag, **stats}

    async def update_resources(self) -> dict[str, Any]:
        if not self.mock_mode and is_windows_process_running("MAA.exe"):
            raise RuntimeError("检测到桌面版 MAA.exe 正在运行，请先关闭 MAA.exe 再更新资源。")

        before = self.get_local_status()
        started = time.monotonic()
        self.update_cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_zip = self.update_cache_dir / f"maa_resource_{int(time.time())}.zip"
        try:
            dl_bytes = await self._download_to_file(self.resource_zip_url, tmp_zip)
            stats = await asyncio.to_thread(self._apply_resource_zip_sync, tmp_zip)
        finally:
            tmp_zip.unlink(missing_ok=True)

        after = self.get_local_status()
        return {
            "updated": True,
            "mode": "resource",
            "downloaded_bytes": dl_bytes,
            "duration_seconds": round(time.monotonic() - started, 2),
            "before": {
                "activity": before.resource_activity,
                "last_updated": before.resource_last_updated,
            },
            "after": {
                "activity": after.resource_activity,
                "last_updated": after.resource_last_updated,
                "gacha": after.resource_gacha,
            },
            **stats,
        }

    async def update_full(self, channel: str = "stable", release_info: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.mock_mode and is_windows_process_running("MAA.exe"):
            raise RuntimeError("检测到桌面版 MAA.exe 正在运行，请先关闭 MAA.exe 再更新 MAA 本体。")

        rel = release_info or await self._fetch_remote_release(channel=channel)
        dl_url = str(rel.get("download_url") or "")
        version_tag = str(rel.get("version") or "")
        if not dl_url:
            raise RuntimeError(f"未在 GitHub Releases ({channel}) 找到适合 win-x64 的 MAA 压缩包。")

        before = self.get_local_status()
        started = time.monotonic()
        self.update_cache_dir.mkdir(parents=True, exist_ok=True)

        # Reuse an already-downloaded staged full zip for this exact version if MaaCore.dll is now unlocked!
        dll_locked = False if self.mock_mode else is_file_locked(self.maa_dir / "MaaCore.dll")
        if (
            not dll_locked
            and self._pending_zip_path.is_file()
            and self._pending_meta_path.is_file()
            and before.pending_full_update
            and (not version_tag or before.pending_full_update == version_tag)
        ):
            applied = await asyncio.to_thread(self.apply_pending_full_update)
            if applied and applied.get("applied"):
                after = self.get_local_status()
                return {
                    "updated": True,
                    "mode": "full_from_staged",
                    "before_version": before.binary_version or "unknown",
                    "after_version": after.binary_version or version_tag,
                    "downloaded_bytes": 0,
                    "duration_seconds": round(time.monotonic() - started, 2),
                    "after": after.to_dict(),
                    **{k: v for k, v in applied.items() if k not in ("applied", "version")},
                }

        tmp_zip = self.update_cache_dir / f"maa_full_{version_tag or int(time.time())}.zip"

        dl_bytes = await self._download_to_file(dl_url, tmp_zip)

        dll_locked = False if self.mock_mode else is_file_locked(self.maa_dir / "MaaCore.dll")
        if dll_locked:
            # Extract resource/ immediately so the new event works right away, and stage binary zip for next apply!
            res_stats = await asyncio.to_thread(self._apply_resource_zip_sync, tmp_zip)
            shutil.move(str(tmp_zip), str(self._pending_zip_path))
            self._pending_meta_path.write_text(
                json.dumps({"version": version_tag, "staged_at": time.time()}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            after = self.get_local_status()
            return {
                "updated": True,
                "mode": "resource_now_binary_staged",
                "target_version": version_tag,
                "downloaded_bytes": dl_bytes,
                "duration_seconds": round(time.monotonic() - started, 2),
                "binary_staged_for_restart": True,
                "note": (
                    f"检测到 MaaCore.dll 当前正被占用，已立即热更新 resource/ 资源"
                    f"（活动更新至 {after.resource_activity}），并将 {version_tag} 本体包暂存；"
                    "等占用进程释放后再次调用 arknights_update_maa(target='full') 即可直接秒应用暂存包（无需重复下载，也无需重启 agy-qq）！"
                ),
                "after": after.to_dict(),
                **res_stats,
            }

        try:
            stats = await asyncio.to_thread(self._apply_full_zip_sync, tmp_zip, version_tag)
        finally:
            tmp_zip.unlink(missing_ok=True)

        after = self.get_local_status()
        return {
            "updated": True,
            "mode": "full",
            "before_version": before.binary_version or "unknown",
            "after_version": after.binary_version or version_tag,
            "downloaded_bytes": dl_bytes,
            "duration_seconds": round(time.monotonic() - started, 2),
            "after": after.to_dict(),
            **stats,
        }

    async def update(
        self,
        target: str = "auto",
        channel: str = "stable",
        force: bool = False,
    ) -> dict[str, Any]:
        """Run MAA update: target='auto' (smart), 'resource' (fast hot-update), or 'full'/'binary' (binary + resource)."""
        t = (target or "auto").strip().lower()
        if t == "binary":
            t = "full"
        if t not in ("auto", "resource", "full"):
            raise ValueError(f"Unsupported update target: {target} (expected 'auto', 'resource', 'full', or 'binary')")

        if self.mock_mode and self._external_client is None:
            return {
                "mock_mode": True,
                "updated": False,
                "target": t,
                "message": "Mock 模式下跳过实际 MAA 下载更新。",
            }

        check = await self.check_updates(channel=channel)

        if t == "resource":
            if not force and not check["resource_update_available"]:
                return {
                    "updated": False,
                    "mode": "resource",
                    "message": f"MAA 资源已是最新（{check['local']['resource_last_updated']}，当前活动：{check['local']['resource_activity']}）。传 force=true 可强制重装资源。",
                    "check": check,
                }
            return await self.update_resources()

        if t == "full":
            if not force and not check["binary_update_available"]:
                return {
                    "updated": False,
                    "mode": "full",
                    "message": f"MAA 本体已是最新（{check['local']['binary_version']}）。传 force=true 可强制覆盖重装。",
                    "check": check,
                }
            res = await self.update_full(channel=channel, release_info=check.get("remote_binary"))
            # If MaaResource repo is even newer than the binary release's bundled resource, hot-update resource too!
            post_res_ts = self.get_local_status().resource_last_updated
            remote_res_ts = (check.get("remote_resource") or {}).get("last_updated", "")
            if remote_res_ts and (not post_res_ts or remote_res_ts > post_res_ts):
                res["resource_followup"] = await self.update_resources()
            return res

        # target == "auto"
        if check["binary_update_available"]:
            res = await self.update_full(channel=channel, release_info=check.get("remote_binary"))
            post_res_ts = self.get_local_status().resource_last_updated
            remote_res_ts = (check.get("remote_resource") or {}).get("last_updated", "")
            if remote_res_ts and (not post_res_ts or remote_res_ts > post_res_ts):
                res["resource_followup"] = await self.update_resources()
            return res

        if check["resource_update_available"] or force:
            return await self.update_resources()

        return {
            "updated": False,
            "mode": "auto",
            "message": (
                f"MAA 本体（{check['local']['binary_version']}）与资源（{check['local']['resource_last_updated']}，"
                f"活动：{check['local']['resource_activity']}）均已是最新，无需更新。"
            ),
            "check": check,
        }
