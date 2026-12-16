"""Describe this instance, check GitHub releases, and run online updates."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import datetime
from importlib import metadata
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Any, cast
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import httpx

from muse_connect import __version__
from muse_connect.channels.base import ChannelRegistry
from muse_connect.config import Settings
from muse_connect.models import (
    AboutInfo,
    BackupInfo,
    DeployMode,
    ReleaseAsset,
    UpdateChannel,
    UpdateCheckResult,
    UpdateJobStatus,
    UpdateStrategy,
    utc_now,
)
from muse_connect.proxy import ProxyManager, ProxyRequiredError

_VERSION_PATTERN = re.compile(
    r"[vV]?(?P<core>[0-9]+(?:\.[0-9]+)*)"
    r"(?P<prerelease>-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)

_LOG = logging.getLogger(__name__)

_DEPLOY_MODES = ("docker", "git_source", "pip")
_UPGRADE_COMMANDS: dict[DeployMode, str] = {
    "docker": "docker compose pull && docker compose up -d",
    "git_source": "git pull origin main && uv sync && cd web && npm ci && npm run build",
    "pip": "pip install -U muse-connect",
}
_ACTIVE_STATES = {"preflight", "backing_up", "triggering"}
_BACKUP_SUFFIXES = (".db-wal", ".db-shm", ".db", ".dbtmp", ".tmp")
_BACKUP_EXCLUDED_DIRS = {"media", "__pycache__", ".cache", "backups"}
_BACKUP_PATTERN = re.compile(r"^museconnect-backup-\d{8}-\d{6}-v.+?-[0-9a-f]{6}\.zip$")
_COPY_CHUNK = 1024 * 1024
_MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
_MAX_ARCHIVE_FILES = 4000
_MAX_STATIC_FILES = 4000
_RESTORE_TREES = ("muse-cli", "profiles", "acp_sessions", "compat_files")
_RESTORE_FILES = ("acp_threads.json", ".env")
_SENSITIVE_RESTORE_FILES = frozenset(
    {".env", "muse-cli/cookies.txt", "muse-cli/profiles.key"}
)
_SELF_UPDATE_CMD_TIMEOUT = 300.0
_CREDENTIAL_URL_RE = re.compile(r"(https?|socks5h?)://[^@\s/]+@", re.IGNORECASE)
_GITHUB_DOWNLOAD_HOSTS = frozenset(
    {
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "codeload.github.com",
    }
)
_PRERELEASE_NUMERIC = re.compile(r"^[0-9]+$")


def _parse_version(
    raw: str,
) -> tuple[tuple[int, ...], tuple[int | str, ...] | None] | None:
    match = _VERSION_PATTERN.fullmatch(raw.strip())
    if match is None:
        return None
    try:
        core = tuple(int(part) for part in match["core"].split("."))
    except ValueError:
        return None
    prerelease_raw = match["prerelease"]
    if prerelease_raw is None:
        return core, None
    identifiers: list[int | str] = []
    for item in prerelease_raw[1:].split("."):
        if not item:
            return None
        identifiers.append(int(item) if _PRERELEASE_NUMERIC.fullmatch(item) else item)
    return core, tuple(identifiers)


def parse_semver(raw: str) -> tuple[int, ...]:
    """Return the numeric core of a release tag."""
    version = _parse_version(raw)
    return version[0] if version else (0, 0, 0)


def _compare_versions(
    latest: tuple[tuple[int, ...], tuple[int | str, ...] | None],
    current: tuple[tuple[int, ...], tuple[int | str, ...] | None],
) -> int:
    latest_core, latest_pre = latest
    current_core, current_pre = current
    width = max(len(latest_core), len(current_core))
    latest_padded = latest_core + (0,) * (width - len(latest_core))
    current_padded = current_core + (0,) * (width - len(current_core))
    if latest_padded != current_padded:
        return 1 if latest_padded > current_padded else -1
    if latest_pre is None or current_pre is None:
        if latest_pre is None and current_pre is None:
            return 0
        return 1 if latest_pre is None else -1
    for left, right in zip(latest_pre, current_pre, strict=False):
        if left == right:
            continue
        left_numeric, right_numeric = isinstance(left, int), isinstance(right, int)
        if left_numeric and right_numeric:
            return 1 if left > right else -1
        if left_numeric != right_numeric:
            return -1 if left_numeric else 1
        return 1 if str(left) > str(right) else -1
    if len(latest_pre) == len(current_pre):
        return 0
    return 1 if len(latest_pre) > len(current_pre) else -1


def is_newer_version(latest: str, current: str) -> bool:
    latest_version, current_version = _parse_version(latest), _parse_version(current)
    if latest_version is None or current_version is None:
        return False
    return _compare_versions(latest_version, current_version) > 0


def _is_trusted_download_url(url: str, origin_url: str) -> bool:
    try:
        parsed = urlsplit(url)
        origin = urlsplit(origin_url)
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"} or not host:
        return False
    if parsed.scheme.lower() == "https" and host in _GITHUB_DOWNLOAD_HOSTS:
        return True
    # Same-origin redirects (including local/test mock servers) stay permitted.
    return (
        parsed.scheme.lower() == origin.scheme.lower()
        and parsed.netloc.lower() == origin.netloc.lower()
    )


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _static_dir() -> Path:
    override = os.environ.get("MUSE_CONNECT_STATIC_DIR", "").strip()
    if override:
        return Path(override).resolve()
    return (Path(__file__).resolve().parents[1] / "web" / "static").resolve()


def _is_writable_dir(path: Path) -> bool:
    current = path
    while not current.exists():
        parent = current.parent
        if parent == current:
            return False
        current = parent
    return current.is_dir() and os.access(current, os.W_OK)


def detect_deploy_mode() -> DeployMode:
    """Return docker, git_source or pip for the running installation."""
    override = os.environ.get("MUSE_CONNECT_DEPLOY_MODE", "").strip().lower()
    if override in _DEPLOY_MODES:
        return cast(DeployMode, override)
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return "docker"
    if (_project_root() / ".git").exists():
        return "git_source"
    return "pip"


def detect_update_strategy(
    settings: Settings, deploy_mode: DeployMode | None = None
) -> UpdateStrategy:
    """Return the active one-click update strategy for this installation."""
    if settings.update_webhook_url.strip():
        return "webhook"
    mode = deploy_mode or detect_deploy_mode()
    if mode == "git_source":
        if shutil.which("git") and (_project_root() / ".git").exists():
            return "git_self"
        return "manual"
    if mode == "pip":
        package_root = Path(__file__).resolve().parents[2]
        if _is_writable_dir(package_root) and _is_writable_dir(_static_dir()):
            return "pip_self"
        return "manual"
    if mode == "docker":
        self_dir = os.environ.get("MUSE_CONNECT_SELF_UPDATE_DIR", "").strip()
        if (
            self_dir
            and Path(self_dir).is_dir()
            and _is_writable_dir(Path(self_dir))
            and _is_writable_dir(_static_dir())
        ):
            return "docker_self"
        return "manual"
    return "manual"


def upgrade_command(deploy_mode: DeployMode) -> str:
    return _UPGRADE_COMMANDS[deploy_mode]


def _normalize_release_tag(raw: str) -> tuple[str, str]:
    cleaned = raw.strip()
    if not cleaned or cleaned.startswith("-") or _parse_version(cleaned) is None:
        raise ValueError("目标版本号格式无效。")
    version = cleaned[1:] if cleaned.startswith(("v", "V")) else cleaned
    return version, f"v{version}"


def _sanitize_output(text: str) -> str:
    masked = _CREDENTIAL_URL_RE.sub(r"\1://***@", text)
    lines = [line.strip() for line in masked.splitlines() if line.strip()]
    tail = "\n".join(lines[-8:])
    return tail[-600:] if len(tail) > 600 else tail


def _parse_sha256_sums(raw: str, filename: str) -> str | None:
    for line in raw.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts
        name = name.lstrip("*").strip()
        if Path(name).name == filename and re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            return digest.lower()
    return None


def _extract_static_tarball(
    archive_bytes: bytes, dest_dir: Path, *, expected_sha256: str | None = None
) -> None:
    if expected_sha256:
        actual = hashlib.sha256(archive_bytes).hexdigest().lower()
        if not hmac.compare_digest(actual, expected_sha256.lower()):
            raise ValueError("前端静态资源 SHA-256 校验失败，已中止更新。")
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".static-stage-", dir=dest_dir.parent))
    backup_old: Path | None = None
    try:
        total_bytes = 0
        file_count = 0
        staging_root = staging.resolve()
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tar:
            for member in tar.getmembers():
                if member.issym() or member.islnk() or member.isdev():
                    raise ValueError(f"静态资源包包含不安全条目：{member.name}")
                rel = Path(member.name)
                if rel.is_absolute() or ".." in rel.parts:
                    raise ValueError(f"静态资源包路径越界：{member.name}")
                if not rel.parts or rel.parts == (".",):
                    continue
                target = (staging_root / rel).resolve()
                if target != staging_root and staging_root not in target.parents:
                    raise ValueError(f"静态资源包路径越界：{member.name}")
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    file_count += 1
                    total_bytes += max(0, member.size)
                    if file_count > _MAX_STATIC_FILES or total_bytes > _MAX_ARCHIVE_BYTES:
                        raise ValueError("静态资源包体积或文件数量超出安全上限。")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    extracted = tar.extractfile(member)
                    if extracted is None:
                        continue
                    with extracted, target.open("wb") as out:
                        shutil.copyfileobj(extracted, out, _COPY_CHUNK)
        if not (staging_root / "index.html").is_file():
            raise ValueError("静态资源包缺少 index.html。")
        if dest_dir.exists():
            backup_old = dest_dir.parent / f".static-prev-{uuid4().hex[:8]}"
            dest_dir.rename(backup_old)
        try:
            staging.rename(dest_dir)
            staging = None  # type: ignore[assignment]
        except Exception:
            if backup_old is not None and backup_old.exists() and not dest_dir.exists():
                with suppress(OSError):
                    backup_old.rename(dest_dir)
            raise
    finally:
        if staging is not None and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        if backup_old is not None and backup_old.exists():
            shutil.rmtree(backup_old, ignore_errors=True)


def _is_http_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        port = parsed.port
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and (port is None or port > 0)
            and not parsed.fragment
            and not any(char.isspace() for char in url)
        )
    except ValueError:
        return False


def _release_assets(release: dict[str, Any]) -> list[ReleaseAsset]:
    raw_assets = release.get("assets")
    if raw_assets is None:
        return []
    if not isinstance(raw_assets, list):
        raise ValueError("GitHub 返回的 Release 附件格式无效。")
    assets: list[ReleaseAsset] = []
    for item in raw_assets:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        size = item.get("size")
        url = item.get("browser_download_url") or item.get("download_url") or ""
        assets.append(
            ReleaseAsset(
                name=name.strip(),
                size=size if isinstance(size, int) and size >= 0 else 0,
                download_url=url if isinstance(url, str) else "",
            )
        )
    return assets


class UpdateChecker:
    def __init__(
        self, settings: Settings, proxy_manager: ProxyManager, *, cache_ttl_sec: float = 600.0
    ) -> None:
        self._settings = settings
        self._proxy_manager = proxy_manager
        self._cache_ttl_sec = cache_ttl_sec
        self._cached_result: UpdateCheckResult | None = None
        self._cached_at = 0.0
        self._cached_repo: str | None = None
        self._cached_channel: UpdateChannel | None = None
        self._cached_etag: str | None = None

    @property
    def settings(self) -> Settings:
        return self._settings

    async def check(
        self, *, force: bool = False, channel: UpdateChannel | None = None
    ) -> UpdateCheckResult:
        repo = self._settings.update_check_repo
        active_channel: UpdateChannel = channel or self._settings.update_channel
        cached = self._cached_result
        if (
            not force
            and cached is not None
            and repo == self._cached_repo
            and active_channel == self._cached_channel
            and monotonic() - self._cached_at < self._cache_ttl_sec
        ):
            return cached
        etag = (
            self._cached_etag
            if not force
            and self._cached_etag
            and repo == self._cached_repo
            and active_channel == self._cached_channel
            else None
        )
        result = await self._fetch_latest(repo, active_channel, etag)
        if result is None:
            if self._cached_result is not None:
                self._cached_at = monotonic()
                return self._cached_result
            return self._empty_result(active_channel)
        self._cached_result = result
        self._cached_at = monotonic()
        self._cached_repo = repo
        self._cached_channel = active_channel
        return result

    def _empty_result(self, channel: UpdateChannel) -> UpdateCheckResult:
        return self._decorate(UpdateCheckResult(current_version=__version__), channel)

    def _decorate(self, result: UpdateCheckResult, channel: UpdateChannel) -> UpdateCheckResult:
        mode = detect_deploy_mode()
        strategy = detect_update_strategy(self._settings, mode)
        return result.model_copy(
            update={
                "channel": channel,
                "deploy_mode": mode,
                "webhook_configured": bool(self._settings.update_webhook_url.strip()),
                "webhook_mode": self._settings.update_webhook_mode,
                "can_update": strategy != "manual",
                "update_strategy": strategy,
                "upgrade_command": upgrade_command(mode),
            }
        )

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"MuseConnect/{__version__}",
        }
        token = self._settings.update_github_token.strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def _fetch_latest(
        self, repo: str, channel: UpdateChannel, etag: str | None
    ) -> UpdateCheckResult | None:
        if channel == "prerelease":
            url = f"https://api.github.com/repos/{repo}/releases?per_page=10"
        else:
            url = f"https://api.github.com/repos/{repo}/releases/latest"
        headers = self._headers()
        if etag:
            headers["If-None-Match"] = etag
        try:
            kwargs = self._proxy_manager.httpx_client_kwargs(
                "update_check", target_url=url, timeout=15.0
            )
            async with httpx.AsyncClient(**kwargs) as client:
                response = await client.get(url, headers=headers)
            if response.status_code == 304:
                return None
            if response.status_code == 404:
                return self._decorate(
                    UpdateCheckResult(current_version=__version__, error="仓库尚未发布 Release。"),
                    channel,
                )
            response.raise_for_status()
            release = self._pick_release(response.json(), channel)
            if release is None:
                return self._decorate(
                    UpdateCheckResult(current_version=__version__, error="仓库尚未发布 Release。"),
                    channel,
                )
            tag = release.get("tag_name")
            if not isinstance(tag, str) or not (tag := tag.strip()):
                raise ValueError("GitHub 返回的 Release 缺少 tag_name。")
            notes = release.get("body")
            if notes is not None and not isinstance(notes, str):
                raise ValueError("GitHub 返回的 Release 正文格式无效。")
            latest = tag[1:] if tag.startswith(("v", "V")) else tag
            result = UpdateCheckResult(
                current_version=__version__,
                latest_version=latest,
                has_update=is_newer_version(latest, __version__),
                release_url=release.get("html_url") or "",
                release_name=release.get("name") or "",
                published_at=release.get("published_at"),
                release_notes=(notes or "")[:6000],
                assets=_release_assets(release),
            )
            cached_etag = response.headers.get("etag")
            self._cached_etag = cached_etag if cached_etag and cached_etag.strip() else None
            return self._decorate(result, channel)
        except ProxyRequiredError as exc:
            error = str(exc)
        except httpx.HTTPStatusError as exc:
            error = f"检查更新失败：GitHub 返回 HTTP {exc.response.status_code}。"
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
            error = f"检查更新失败：{str(exc) or type(exc).__name__}"
        return self._decorate(UpdateCheckResult(current_version=__version__, error=error), channel)

    @staticmethod
    def _pick_release(payload: Any, channel: UpdateChannel) -> dict[str, Any] | None:
        if channel == "stable":
            if not isinstance(payload, dict):
                raise ValueError("GitHub 返回的 Release 数据须为对象。")
            return payload
        if not isinstance(payload, list):
            raise ValueError("GitHub 返回的 Release 列表格式无效。")
        for item in payload:
            if isinstance(item, dict) and not item.get("draft"):
                return item
        return None

    def build_about_info(self, *, started_at: datetime, channels: ChannelRegistry) -> AboutInfo:
        try:
            muse_cli_version = metadata.version("muse-cli")
        except metadata.PackageNotFoundError:
            muse_cli_version = ""

        statuses = channels.statuses()
        repo_url = f"https://github.com/{self._settings.update_check_repo}"
        mode = detect_deploy_mode()
        strategy = detect_update_strategy(self._settings, mode)
        return AboutInfo(
            version=__version__,
            description="连接 Meta Muse、即时通讯平台和 ACP 客户端的自托管网关。",
            repo_url=repo_url,
            releases_url=f"{repo_url}/releases",
            python_version=sys.version.split()[0],
            muse_cli_version=muse_cli_version,
            ffmpeg_available=shutil.which("ffmpeg") is not None,
            mock_mode=self._settings.muse_connect_mock,
            uptime_seconds=max(0, int((utc_now() - started_at).total_seconds())),
            started_at=started_at,
            enabled_channels=[status.channel.value for status in statuses if status.enabled],
            connected_channels=[status.channel.value for status in statuses if status.connected],
            deploy_mode=mode,
            update_channel=self._settings.update_channel,
            webhook_configured=bool(self._settings.update_webhook_url.strip()),
            can_update=strategy != "manual",
            update_strategy=strategy,
        )


class BackupManager:
    """Crash-consistent SQLite hot backups of the runtime data directory."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def backups_dir(self) -> Path:
        return self._settings.backups_dir

    def _sqlite_paths(self) -> list[Path]:
        data_dir = self._settings.data_dir
        paths = [self._settings.db_path]
        profiles = data_dir / "profiles"
        if profiles.is_dir():
            paths.extend(sorted(profiles.glob("*/muse_connect.db")))
        return [path for path in paths if path.is_file()]

    @contextmanager
    def _hot_copy(self, source: Path) -> Iterator[Path]:
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        handle, raw = tempfile.mkstemp(prefix=".hotcopy-", suffix=".dbtmp", dir=self.backups_dir)
        os.close(handle)
        snapshot = Path(raw)
        try:
            with contextlib.closing(sqlite3.connect(str(source), timeout=10)) as src:
                with contextlib.closing(sqlite3.connect(str(snapshot))) as dst:
                    src.backup(dst)
            yield snapshot
        finally:
            with suppress(OSError):
                snapshot.unlink()

    def _add_tree(
        self,
        archive: zipfile.ZipFile,
        root: Path,
        prefix: str,
        *,
        skip_names: frozenset[str] = frozenset(),
    ) -> None:
        if not root.is_dir():
            return
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                name
                for name in dirnames
                if name not in _BACKUP_EXCLUDED_DIRS and not name.startswith(".hotcopy-")
            )
            base = Path(dirpath)
            for filename in sorted(filenames):
                if (
                    filename in skip_names
                    or filename.endswith(_BACKUP_SUFFIXES)
                    or filename.startswith(".hotcopy-")
                ):
                    continue
                path = base / filename
                try:
                    archive.write(path, (Path(prefix) / path.relative_to(root)).as_posix())
                except OSError:
                    continue

    def create_backup(self, note: str = "", *, include_secrets: bool = True) -> BackupInfo:
        return self._create_backup(note, include_secrets=include_secrets)

    def _create_backup(
        self,
        note: str = "",
        *,
        include_secrets: bool = True,
        preserve: str | None = None,
    ) -> BackupInfo:
        settings = self._settings
        backups_dir = self.backups_dir
        backups_dir.mkdir(parents=True, exist_ok=True)
        data_dir = settings.data_dir
        created_at = utc_now()
        short_id = uuid4().hex[:6]
        filename = (
            f"museconnect-backup-{created_at.strftime('%Y%m%d-%H%M%S')}"
            f"-v{__version__}-{short_id}.zip"
        )
        target = backups_dir / filename
        partial = backups_dir / f".{filename}.part"
        manifest = {
            "backup_id": filename,
            "version": __version__,
            "created_at": created_at.isoformat(),
            "note": note,
            "deploy_mode": detect_deploy_mode(),
            "include_secrets": include_secrets,
        }
        try:
            with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(
                    "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2)
                )
                for db_path in self._sqlite_paths():
                    arcname = db_path.relative_to(data_dir).as_posix()
                    with self._hot_copy(db_path) as snapshot:
                        archive.write(snapshot, arcname)
                skip = frozenset() if include_secrets else frozenset({"cookies.txt", "profiles.key"})
                self._add_tree(
                    archive, settings.muse_config_dir, "muse-cli", skip_names=skip
                )
                self._add_tree(archive, data_dir / "profiles", "profiles")
                for name in ("acp_threads.json",):
                    path = data_dir / name
                    if path.is_file():
                        archive.write(path, name)
                self._add_tree(archive, data_dir / "acp_sessions", "acp_sessions")
                self._add_tree(archive, data_dir / "compat_files", "compat_files")
                env_file = Path.cwd() / ".env"
                if include_secrets and env_file.is_file():
                    archive.write(env_file, ".env")
            if os.name == "posix":
                with suppress(OSError):
                    os.chmod(partial, 0o600)
            partial.replace(target)
        finally:
            with suppress(OSError):
                partial.unlink()
        info = BackupInfo(
            backup_id=filename,
            filename=filename,
            version=__version__,
            size_bytes=target.stat().st_size,
            created_at=created_at,
            note=note,
            include_secrets=include_secrets,
        )
        self.prune(protect=filename, preserve=preserve)
        return info

    def _read_manifest(self, path: Path) -> dict[str, Any]:
        try:
            with zipfile.ZipFile(path) as archive:
                payload = json.loads(archive.read("manifest.json"))
            return payload if isinstance(payload, dict) else {}
        except (OSError, KeyError, ValueError, zipfile.BadZipFile):
            return {}

    def list_backups(self) -> list[BackupInfo]:
        backups_dir = self.backups_dir
        if not backups_dir.is_dir():
            return []
        infos: list[BackupInfo] = []
        for path in backups_dir.glob("museconnect-backup-*.zip"):
            if not path.is_file() or not _BACKUP_PATTERN.fullmatch(path.name):
                continue
            manifest = self._read_manifest(path)
            created_raw = manifest.get("created_at")
            created_at = utc_now()
            if isinstance(created_raw, str):
                try:
                    created_at = datetime.fromisoformat(created_raw)
                except ValueError:
                    pass
            else:
                with suppress(OSError):
                    created_at = datetime.fromtimestamp(path.stat().st_mtime, tz=utc_now().tzinfo)
            try:
                size_bytes = path.stat().st_size
            except OSError:
                continue
            infos.append(
                BackupInfo(
                    backup_id=path.name,
                    filename=path.name,
                    version=str(manifest.get("version") or ""),
                    size_bytes=size_bytes,
                    created_at=created_at,
                    note=str(manifest.get("note") or ""),
                    include_secrets=manifest.get("include_secrets") is not False,
                )
            )
        infos.sort(key=lambda item: item.created_at, reverse=True)
        return infos

    def resolve_backup_path(self, backup_id: str) -> Path:
        if (
            not backup_id
            or backup_id != Path(backup_id).name
            or "/" in backup_id
            or "\\" in backup_id
            or not _BACKUP_PATTERN.fullmatch(backup_id)
        ):
            raise ValueError("备份 ID 无效。")
        backups_dir = self.backups_dir.resolve()
        path = (backups_dir / backup_id).resolve()
        if path.parent != backups_dir:
            raise ValueError("备份 ID 无效。")
        if not path.is_file():
            raise FileNotFoundError(backup_id)
        return path

    def prune(self, *, protect: str | None = None, preserve: str | None = None) -> int:
        keep = self._settings.update_backup_keep
        protected = {item for item in (protect, preserve) if item}
        backups = [info for info in self.list_backups() if info.backup_id not in protected]
        removed = 0
        for info in backups[max(0, keep - len(protected)) :]:
            try:
                path = self.resolve_backup_path(info.backup_id)
            except (ValueError, FileNotFoundError):
                continue
            with suppress(OSError):
                path.unlink()
                removed += 1
        return removed

    def delete_backup(self, backup_id: str) -> bool:
        try:
            path = self.resolve_backup_path(backup_id)
        except (ValueError, FileNotFoundError):
            return False
        try:
            path.unlink()
        except OSError:
            return False
        return True

    @staticmethod
    def _member_path(name: str) -> tuple[Path, bool]:
        if not isinstance(name, str) or not name or "\x00" in name:
            raise ValueError("备份归档包含无效路径。")
        if "\\" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
            raise ValueError("备份归档包含不安全路径。")
        is_dir = name.endswith("/")
        raw = name[:-1] if is_dir else name
        parts = PurePosixPath(raw).parts
        if (
            not parts
            or raw.startswith("/")
            or any(segment in ("", ".", "..") for segment in raw.split("/"))
        ):
            raise ValueError("备份归档包含越界路径。")
        return Path(*parts), is_dir

    def _extract_restore_archive(
        self, archive: zipfile.ZipFile, staging: Path
    ) -> list[str]:
        infos = archive.infolist()
        if len(infos) > _MAX_ARCHIVE_FILES:
            raise ValueError("备份归档文件数超过上限。")
        seen: set[str] = set()
        total = 0
        for info in infos:
            rel, is_dir = self._member_path(info.filename)
            if stat.S_ISLNK((info.external_attr >> 16) & 0xFFFF):
                raise ValueError("备份归档不允许包含符号链接。")
            if info.flag_bits & 0x1:
                raise ValueError("备份归档不允许包含加密条目。")
            if info.filename in seen:
                raise ValueError("备份归档包含重复条目。")
            seen.add(info.filename)
            target = (staging / rel).resolve()
            if not target.is_relative_to(staging.resolve()):
                raise ValueError("备份归档包含越界路径。")
            if not is_dir:
                if info.file_size < 0:
                    raise ValueError("备份归档包含无效条目。")
                total += info.file_size
                if total > _MAX_ARCHIVE_BYTES:
                    raise ValueError("备份归档解压体积超过上限。")
        if "manifest.json" not in seen:
            raise ValueError("备份归档缺少 manifest.json。")

        restored: list[str] = []
        written = 0
        staging_root = staging.resolve()
        for info in infos:
            rel, is_dir = self._member_path(info.filename)
            target = (staging / rel).resolve()
            if not target.is_relative_to(staging_root):
                raise ValueError("备份归档包含越界路径。")
            if is_dir:
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("wb") as dest:
                while chunk := source.read(_COPY_CHUNK):
                    written += len(chunk)
                    if written > _MAX_ARCHIVE_BYTES:
                        raise ValueError("备份归档解压体积超过上限。")
                    dest.write(chunk)
            restored.append(rel.as_posix())

        try:
            manifest = json.loads((staging / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            raise ValueError("备份 manifest.json 无效。") from None
        if (
            not isinstance(manifest, dict)
            or not isinstance(manifest.get("backup_id"), str)
            or not manifest["backup_id"].strip()
        ):
            raise ValueError("备份 manifest.json 无效。")
        return restored

    @staticmethod
    def _replace_file(source: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, raw = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".restore", dir=target.parent
        )
        temp = Path(raw)
        try:
            os.close(fd)
            shutil.copyfile(source, temp)
            os.replace(temp, target)
        finally:
            with suppress(OSError):
                temp.unlink(missing_ok=True)

    @staticmethod
    def _replace_tree(
        source: Path, target: Path, *, preserve: frozenset[str] = frozenset()
    ) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f".{target.name}.restore-{uuid4().hex}")
        old = target.with_name(f".{target.name}.old-{uuid4().hex}")
        saved_dir: Path | None = None
        saved: list[tuple[str, Path]] = []
        if preserve and target.is_dir():
            for relative in sorted(preserve):
                current = target / relative
                if not current.is_file():
                    continue
                if saved_dir is None:
                    saved_dir = target.with_name(f".{target.name}.preserve-{uuid4().hex}")
                    saved_dir.mkdir(parents=True)
                destination = saved_dir / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(current, destination)
                saved.append((relative, destination))
        try:
            shutil.copytree(source, temp)
            moved = False
            try:
                if target.exists():
                    target.rename(old)
                    moved = True
                temp.rename(target)
                if moved:
                    shutil.rmtree(old, ignore_errors=True)
                return
            except OSError:
                # Windows cannot rename a directory while another process holds a file inside it.
                if moved and old.exists() and not target.exists():
                    old.rename(target)
                with suppress(OSError):
                    if temp.exists():
                        shutil.rmtree(temp, ignore_errors=True)
                if moved and old.exists():
                    with suppress(OSError):
                        shutil.rmtree(old, ignore_errors=True)
            target.mkdir(parents=True, exist_ok=True)
            expected = {
                path.relative_to(source) for path in source.rglob("*") if path.is_file()
            }
            for item in source.rglob("*"):
                if not item.is_file():
                    continue
                relative = item.relative_to(source)
                if relative.suffix == ".db":
                    continue  # SQLite files are updated through the online backup API below.
                BackupManager._replace_file(item, target / relative)
            for existing in list(target.rglob("*")):
                if existing.is_file() and existing.relative_to(target) not in expected:
                    with suppress(OSError):
                        existing.unlink()
        finally:
            if saved and target.is_dir():
                for relative, snapshot in saved:
                    BackupManager._replace_file(snapshot, target / relative)
            if saved_dir is not None:
                with suppress(OSError):
                    shutil.rmtree(saved_dir, ignore_errors=True)

    @staticmethod
    def _restore_profiles_tree(
        source: Path,
        target: Path,
        *,
        preserve_names: frozenset[str] = frozenset(),
    ) -> list[Path]:
        target.mkdir(parents=True, exist_ok=True)
        restored: list[Path] = []
        for item in sorted(source.rglob("*")):
            if not item.is_file():
                continue
            relative = item.relative_to(source)
            if "media" in relative.parts or relative.suffix == ".db":
                continue
            if item.name.endswith(("-wal", "-shm")):
                continue
            if preserve_names and item.name in preserve_names:
                continue
            destination = target / relative
            BackupManager._replace_file(item, destination)
            restored.append(destination)
        return restored

    @staticmethod
    def _restore_sqlite(staged: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        restored = False
        if target.is_file():
            try:
                with contextlib.closing(sqlite3.connect(str(staged), timeout=10)) as source:
                    with contextlib.closing(sqlite3.connect(str(target), timeout=10)) as dest:
                        source.backup(dest)
                        with suppress(sqlite3.Error):
                            dest.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                restored = True
            except sqlite3.Error:
                restored = False
        if not restored:
            BackupManager._replace_file(staged, target)
        for suffix in ("-wal", "-shm"):
            with suppress(OSError):
                Path(f"{target}{suffix}").unlink(missing_ok=True)

    def restore_backup(
        self, backup_id: str, *, create_pre_snapshot: bool = True
    ) -> dict[str, Any]:
        path = self.resolve_backup_path(backup_id)
        pre_backup_id: str | None = None
        settings = self._settings
        data_dir = settings.data_dir
        data_dir.mkdir(parents=True, exist_ok=True)
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        restored_targets: set[Path] = set()
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=self.backups_dir) as temp:
            staging = Path(temp)
            try:
                with zipfile.ZipFile(path) as archive:
                    self._extract_restore_archive(archive, staging)
                manifest = json.loads(
                    (staging / "manifest.json").read_text(encoding="utf-8")
                )
            except (zipfile.BadZipFile, EOFError, OSError, ValueError, UnicodeError):
                raise ValueError("备份归档已损坏或无法读取。") from None
            redacted = manifest.get("include_secrets") is False
            preserve_names = (
                frozenset({"cookies.txt", "profiles.key"})
                if redacted
                else frozenset()
            )
            if create_pre_snapshot:
                pre_backup_id = self._create_backup(
                    note=f"pre-restore:{backup_id}", preserve=backup_id
                ).backup_id
            for name in _RESTORE_TREES:
                source = staging / name
                if not source.is_dir():
                    continue
                target = data_dir / name
                if name == "profiles":
                    restored = self._restore_profiles_tree(
                        source, target, preserve_names=preserve_names
                    )
                    for item in restored:
                        restored_targets.add(item)
                    continue
                preserve = (
                    frozenset({"cookies.txt", "profiles.key"})
                    if redacted and name == "muse-cli"
                    else frozenset()
                )
                self._replace_tree(source, target, preserve=preserve)
                for item in source.rglob("*"):
                    if not item.is_file():
                        continue
                    if preserve and item.name in preserve:
                        continue
                    restored_targets.add(target / item.relative_to(source))
            for name in _RESTORE_FILES:
                source = staging / name
                if not source.is_file() or (redacted and name == ".env"):
                    continue
                target = Path.cwd() / ".env" if name == ".env" else data_dir / name
                self._replace_file(source, target)
                restored_targets.add(target)
            main_db = staging / "muse_connect.db"
            if main_db.is_file():
                target = data_dir / "muse_connect.db"
                self._restore_sqlite(main_db, target)
                restored_targets.add(target)
            staged_profiles = staging / "profiles"
            if staged_profiles.is_dir():
                for db in sorted(staged_profiles.rglob("*.db")):
                    target = data_dir / db.relative_to(staging)
                    self._restore_sqlite(db, target)
                    restored_targets.add(target)

        if os.name == "posix":
            for relative in _SENSITIVE_RESTORE_FILES:
                target = Path.cwd() / ".env" if relative == ".env" else data_dir / relative
                if target.is_file():
                    with suppress(OSError):
                        os.chmod(target, 0o600)
            for tree in _RESTORE_TREES:
                root = data_dir / tree
                if not root.is_dir():
                    continue
                for path in root.rglob("*"):
                    if path.is_file() and path.name in {"cookies.txt", "profiles.key"}:
                        with suppress(OSError):
                            os.chmod(path, 0o600)
        return {
            "ok": True,
            "backup_id": backup_id,
            "pre_backup_id": pre_backup_id,
            "restored_files": len(restored_targets),
            "restart_required": True,
        }


class UpdateBusyError(RuntimeError):
    """Raised when an online update is already in progress."""


class OnlineUpdateManager:
    """Run hot backups, native self-updates, or configured updater webhooks."""

    def __init__(
        self,
        settings: Settings,
        proxy_manager: ProxyManager,
        *,
        checker: UpdateChecker | None = None,
        backups: BackupManager | None = None,
        timeout: float = 15.0,
        restart_callback: Callable[[], None] | None = None,
    ) -> None:
        self._settings = settings
        self._proxy_manager = proxy_manager
        self._checker = checker
        self._backups = backups or BackupManager(settings)
        self._timeout = timeout
        self._restart_callback = restart_callback
        self._status = UpdateJobStatus(state="idle", deploy_mode=detect_deploy_mode())
        self._running = False
        self._subscribers: set[asyncio.Queue[UpdateJobStatus]] = set()
        self._check_task: asyncio.Task[None] | None = None

    @property
    def backups(self) -> BackupManager:
        return self._backups

    @property
    def status(self) -> UpdateJobStatus:
        return self._status.model_copy(deep=True)

    def set_restart_callback(self, callback: Callable[[], None] | None) -> None:
        self._restart_callback = callback

    def subscribe(self) -> asyncio.Queue[UpdateJobStatus]:
        queue: asyncio.Queue[UpdateJobStatus] = asyncio.Queue(maxsize=64)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[UpdateJobStatus]) -> None:
        self._subscribers.discard(queue)

    def _publish(self) -> None:
        snapshot = self._status.model_copy(deep=True)
        for queue in tuple(self._subscribers):
            try:
                queue.put_nowait(snapshot)
            except asyncio.QueueFull:
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                with suppress(asyncio.QueueFull):
                    queue.put_nowait(snapshot)

    def _step(self, status: UpdateJobStatus, message: str, *, log: str | None = None) -> None:
        status.message = message
        status.logs.append(log or message)
        self._status = status
        self._publish()

    def _fail(self, message: str, *, status: UpdateJobStatus) -> UpdateJobStatus:
        status.state = "failed"
        status.error = message
        status.message = message
        status.finished_at = utc_now()
        status.logs.append(message)
        self._status = status
        self._publish()
        return status.model_copy(deep=True)

    async def start_update(
        self,
        target_version: str | None = None,
        create_backup: bool = True,
        *,
        channel: UpdateChannel | None = None,
    ) -> UpdateJobStatus:
        if self._running or self._status.state in _ACTIVE_STATES:
            raise UpdateBusyError("已有更新任务正在执行，请等待完成。")
        # Set synchronously: no await between the guard and the claim.
        self._running = True
        try:
            return await self._run(target_version, create_backup, channel=channel)
        finally:
            self._running = False

    async def _run(
        self,
        target_version: str | None,
        create_backup: bool,
        *,
        channel: UpdateChannel | None = None,
    ) -> UpdateJobStatus:
        mode = detect_deploy_mode()
        strategy = detect_update_strategy(self._settings, mode)
        status = UpdateJobStatus(
            state="preflight",
            deploy_mode=mode,
            target_version=target_version,
            started_at=utc_now(),
            message="正在检查更新条件。",
        )
        status.logs.append(f"部署方式：{mode}，更新模式：{strategy}。")
        self._status = status
        self._publish()

        if strategy == "webhook":
            webhook_url = self._settings.update_webhook_url.strip()
            if not _is_http_url(webhook_url):
                return self._fail(
                    "更新 Webhook 地址无效，请配置为 http:// 或 https:// 地址。", status=status
                )
            return await self._run_webhook_update(status, webhook_url, create_backup)

        if strategy == "manual":
            return self._fail(
                "未配置更新 Webhook。请先设置 UPDATE_WEBHOOK_URL（Docker 推荐叠加 "
                "docker-compose.updater.yml 使用 Watchtower HTTP API），或手动执行："
                f"{upgrade_command(mode)}",
                status=status,
            )

        return await self._run_self_update(
            status, strategy, target_version, create_backup, channel=channel
        )

    async def _create_backup_if_needed(
        self, status: UpdateJobStatus, target_version: str | None, create_backup: bool
    ) -> tuple[str | None, UpdateJobStatus | None]:
        if not create_backup:
            return None, None
        status.state = "backing_up"
        status.message = "正在创建热备份。"
        self._publish()
        try:
            backup = await asyncio.to_thread(
                self._backups.create_backup,
                f"更新至 {target_version or 'latest'} 前自动备份",
            )
        except Exception as exc:  # noqa: BLE001 - surface any backup failure to the UI
            return None, self._fail(
                f"自动备份失败，已终止更新：{str(exc) or type(exc).__name__}", status=status
            )
        status.backup_id = backup.backup_id
        status.logs.append(f"备份完成：{backup.backup_id}。")
        self._publish()
        return backup.backup_id, None

    async def _run_webhook_update(
        self, status: UpdateJobStatus, webhook_url: str, create_backup: bool
    ) -> UpdateJobStatus:
        backup_id, failed = await self._create_backup_if_needed(
            status, status.target_version, create_backup
        )
        if failed is not None:
            return failed

        status.state = "triggering"
        status.message = "正在触发在线更新。"
        self._publish()
        try:
            response = await self._trigger(webhook_url, status, backup_id)
        except ProxyRequiredError as exc:
            return self._fail(f"触发更新失败：{exc}", status=status)
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
            return self._fail(f"触发更新失败：{str(exc) or type(exc).__name__}", status=status)
        if not 200 <= response.status_code < 300:
            status.logs.append(f"Webhook 返回 HTTP {response.status_code}。")
            return self._fail(
                f"触发更新失败：更新服务返回 HTTP {response.status_code}。", status=status
            )

        status.state = "waiting_restart"
        status.message = "已触发在线更新，正在等待容器重启并加载新版本。"
        status.finished_at = utc_now()
        status.logs.append(f"Webhook 返回 HTTP {response.status_code}。")
        self._status = status
        self._publish()
        return status.model_copy(deep=True)

    def _github_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"MuseConnect/{__version__}",
        }
        token = self._settings.update_github_token.strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _subprocess_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["UV_LINK_MODE"] = "copy"
        proxy_url = self._proxy_manager.resolve("update_check", target_url="https://github.com/")
        for key in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            if proxy_url:
                env[key] = proxy_url
            else:
                env.pop(key, None)
        no_proxy = self._proxy_manager.config.no_proxy.strip()
        if no_proxy:
            env["NO_PROXY"] = no_proxy
            env["no_proxy"] = no_proxy
        return env

    async def _run_command(
        self, args: list[str], *, cwd: Path, env: dict[str, str], timeout: float = _SELF_UPDATE_CMD_TIMEOUT
    ) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            raw_out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError as exc:
            with suppress(ProcessLookupError):
                proc.kill()
            with suppress(Exception):
                await proc.communicate()
            raise RuntimeError(f"执行命令超时：{' '.join(args[:3])}") from exc
        text = raw_out.decode("utf-8", errors="replace") if raw_out else ""
        return proc.returncode or 0, _sanitize_output(text)

    async def _fetch_release_assets(self, repo: str, tag: str) -> list[ReleaseAsset]:
        url = f"https://api.github.com/repos/{repo}/releases/tags/{tag}"
        kwargs = self._proxy_manager.httpx_client_kwargs(
            "update_check", target_url=url, timeout=max(self._timeout, 30.0)
        )
        async with httpx.AsyncClient(**kwargs) as client:
            response = await client.get(url, headers=self._github_headers())
        if response.status_code == 404:
            return []
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            return []
        return _release_assets(payload)

    async def _download_bytes(
        self, url: str, *, headers: dict[str, str] | None = None, max_bytes: int = _MAX_ARCHIVE_BYTES
    ) -> bytes:
        origin_url = url
        current = url
        current_headers = dict(headers or {})
        for _ in range(6):
            kwargs = self._proxy_manager.httpx_client_kwargs(
                "update_check", target_url=current, timeout=max(self._timeout, 120.0)
            )
            kwargs["follow_redirects"] = False
            async with httpx.AsyncClient(**kwargs) as client:
                async with client.stream("GET", current, headers=current_headers) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise ValueError("更新包下载重定向缺少目标地址。")
                        target = urljoin(str(response.url), location)
                        if not _is_trusted_download_url(target, origin_url):
                            raise ValueError("更新包下载重定向目标不受信任，已中止。")
                        try:
                            target_host = (urlsplit(target).hostname or "").lower()
                            current_host = (urlsplit(current).hostname or "").lower()
                        except ValueError:
                            raise ValueError("更新包下载重定向目标不受信任，已中止。") from None
                        if target_host != current_host:
                            current_headers = {
                                key: value
                                for key, value in current_headers.items()
                                if key.lower() != "authorization"
                            }
                        current = target
                        continue
                    response.raise_for_status()
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes(_COPY_CHUNK):
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError("下载的更新包超出体积上限。")
                        chunks.append(chunk)
                    return b"".join(chunks)
        raise ValueError("更新包下载重定向次数过多。")

    async def _install_web_static_from_release(
        self, repo: str, tag: str, dest_dir: Path, status: UpdateJobStatus
    ) -> bool:
        assets = await self._fetch_release_assets(repo, tag)
        archive_name = f"muse-connect-web-static-{tag}.tar.gz"
        archive_asset = next((item for item in assets if item.name == archive_name), None)
        if archive_asset is None or not archive_asset.download_url:
            return False
        checksum_asset = next((item for item in assets if item.name == "SHA256SUMS"), None)
        expected_sha256: str | None = None
        dl_headers = {"User-Agent": f"MuseConnect/{__version__}"}
        if checksum_asset is not None and checksum_asset.download_url:
            raw_sums = await self._download_bytes(
                checksum_asset.download_url, headers=dl_headers, max_bytes=1024 * 1024
            )
            expected_sha256 = _parse_sha256_sums(
                raw_sums.decode("utf-8", errors="replace"), archive_name
            )
        if not expected_sha256:
            raise ValueError("Release 缺少有效的 SHA256SUMS 校验条目，已拒绝覆盖前端静态资源。")
        self._step(status, f"正在下载前端静态包 {archive_name}。")
        archive_bytes = await self._download_bytes(archive_asset.download_url, headers=dl_headers)
        self._step(status, "正在校验并更新控制台静态资源。")
        await asyncio.to_thread(
            _extract_static_tarball, archive_bytes, dest_dir, expected_sha256=expected_sha256
        )
        status.logs.append(f"前端静态资源已更新至 {tag}。")
        self._publish()
        return True

    async def _resolve_target_tag(
        self, target_version: str | None, channel: UpdateChannel | None
    ) -> tuple[str, str]:
        if target_version and target_version.strip():
            return _normalize_release_tag(target_version)
        checker = self._checker or UpdateChecker(self._settings, self._proxy_manager)
        checked = await checker.check(force=True, channel=channel)
        if checked.error:
            raise ValueError(checked.error)
        if not checked.latest_version:
            raise ValueError("未找到可用的目标版本。")
        return _normalize_release_tag(checked.latest_version)

    async def _run_self_update(
        self,
        status: UpdateJobStatus,
        strategy: UpdateStrategy,
        target_version: str | None,
        create_backup: bool,
        *,
        channel: UpdateChannel | None = None,
    ) -> UpdateJobStatus:
        try:
            version, tag = await self._resolve_target_tag(target_version, channel)
            env = self._subprocess_env()
        except (ProxyRequiredError, ValueError) as exc:
            return self._fail(f"更新预检失败：{exc}", status=status)
        except (httpx.HTTPError, OSError) as exc:
            return self._fail(f"检查目标版本失败：{str(exc) or type(exc).__name__}", status=status)

        status.target_version = version
        repo = self._settings.update_check_repo
        root = _project_root()
        static_dir = _static_dir()

        if strategy == "git_self":
            git_bin = shutil.which("git")
            if not git_bin or not (root / ".git").exists():
                return self._fail("当前目录缺少 Git 环境，无法执行自动更新。", status=status)
            code, out = await self._run_command(
                [git_bin, "status", "--porcelain", "--untracked-files=no"], cwd=root, env=env
            )
            if code != 0:
                return self._fail(f"检查 Git 工作区状态失败：{out or code}", status=status)
            if out.strip():
                return self._fail(
                    "检测到本地源码存在未提交修改，为避免覆盖改动已中止自动更新。请先提交或暂存修改后再重试。",
                    status=status,
                )
        else:
            if not _is_writable_dir(static_dir):
                return self._fail("前端静态资源目录不可写，无法执行自动更新。", status=status)

        _, failed = await self._create_backup_if_needed(status, version, create_backup)
        if failed is not None:
            return failed

        status.state = "triggering"
        self._step(status, f"正在安装 {tag}。")
        try:
            if strategy == "git_self":
                await self._apply_git_self_update(root, repo, tag, static_dir, env, status)
            else:
                await self._apply_package_self_update(repo, tag, static_dir, env, status)
        except ProxyRequiredError as exc:
            return self._fail(f"更新失败：{exc}", status=status)
        except (httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
            return self._fail(f"更新失败：{str(exc) or type(exc).__name__}", status=status)

        status.state = "waiting_restart"
        status.message = "更新安装完成，正在重启服务并加载新版本。"
        status.finished_at = utc_now()
        status.logs.append(f"{tag} 安装完成，准备重启服务。")
        self._status = status
        self._publish()
        self._schedule_restart()
        return status.model_copy(deep=True)

    async def _apply_git_self_update(
        self,
        root: Path,
        repo: str,
        tag: str,
        static_dir: Path,
        env: dict[str, str],
        status: UpdateJobStatus,
    ) -> None:
        git_bin = shutil.which("git")
        if not git_bin:
            raise RuntimeError("未找到 git 命令。")
        self._step(status, f"正在从远端拉取标签 {tag}。")
        code, out = await self._run_command(
            [git_bin, "fetch", "origin", "--tags", "--force"], cwd=root, env=env
        )
        if code != 0:
            raise RuntimeError(f"git fetch 失败：{out or f'退出码 {code}'}")
        commit_ref = f"{tag}^{{commit}}"
        code, _ = await self._run_command(
            [git_bin, "rev-parse", "--verify", commit_ref], cwd=root, env=env
        )
        if code != 0:
            code, out = await self._run_command(
                [git_bin, "fetch", "origin", "tag", tag, "--no-tags"], cwd=root, env=env
            )
            if code != 0:
                raise RuntimeError(f"未找到发布标签 {tag}：{out or f'退出码 {code}'}")
        branch_code, branch_out = await self._run_command(
            [git_bin, "symbolic-ref", "--quiet", "--short", "HEAD"], cwd=root, env=env
        )
        anc_code, _ = await self._run_command(
            [git_bin, "merge-base", "--is-ancestor", "HEAD", commit_ref], cwd=root, env=env
        )
        self._step(status, f"正在切换源码至 {tag}。")
        if branch_code == 0 and branch_out.strip() and anc_code == 0:
            code, out = await self._run_command(
                [git_bin, "merge", "--ff-only", commit_ref], cwd=root, env=env
            )
        else:
            code, out = await self._run_command(
                [git_bin, "checkout", "--detach", commit_ref], cwd=root, env=env
            )
        if code != 0:
            raise RuntimeError(f"切换版本 {tag} 失败：{out or f'退出码 {code}'}")

        self._step(status, "正在同步 Python 依赖。")
        uv_bin = shutil.which("uv")
        if uv_bin and (root / "uv.lock").is_file():
            code, out = await self._run_command([uv_bin, "sync", "--frozen"], cwd=root, env=env)
            if code != 0:
                code, out = await self._run_command([uv_bin, "sync"], cwd=root, env=env)
        else:
            code, out = await self._run_command(
                [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-e", str(root)],
                cwd=root,
                env=env,
            )
        if code != 0:
            raise RuntimeError(f"同步 Python 依赖失败：{out or f'退出码 {code}'}")

        installed_static = await self._install_web_static_from_release(repo, tag, static_dir, status)
        if not installed_static:
            npm_bin = shutil.which("npm")
            web_dir = root / "web"
            if not npm_bin or not (web_dir / "package.json").is_file():
                raise RuntimeError(
                    f"Release {tag} 未附带预构建前端包且本机未安装 npm，无法更新前端资源。"
                )
            self._step(status, "未找到预构建前端包，正在本机构建前端。")
            install_cmd = [npm_bin, "ci"] if (web_dir / "package-lock.json").is_file() else [npm_bin, "install"]
            code, out = await self._run_command(install_cmd, cwd=web_dir, env=env)
            if code != 0:
                raise RuntimeError(f"前端依赖安装失败：{out or f'退出码 {code}'}")
            code, out = await self._run_command([npm_bin, "run", "build"], cwd=web_dir, env=env)
            if code != 0:
                raise RuntimeError(f"前端构建失败：{out or f'退出码 {code}'}")

    async def _apply_package_self_update(
        self,
        repo: str,
        tag: str,
        static_dir: Path,
        env: dict[str, str],
        status: UpdateJobStatus,
    ) -> None:
        tarball_url = f"https://api.github.com/repos/{repo}/tarball/{tag}"
        self._step(status, f"正在下载源码包 {tag}。")
        archive_bytes = await self._download_bytes(tarball_url, headers=self._github_headers())
        tmp_dir = Path(tempfile.mkdtemp(prefix="muse-self-update-"))
        try:
            archive_path = tmp_dir / f"muse-connect-{tag}.tar.gz"
            await asyncio.to_thread(archive_path.write_bytes, archive_bytes)
            self._step(status, "正在安装新版本 Python 包。")
            uv_bin = shutil.which("uv")
            if uv_bin:
                cmd = [
                    uv_bin,
                    "pip",
                    "install",
                    "--python",
                    sys.executable,
                    "--upgrade",
                    str(archive_path),
                ]
            else:
                cmd = [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--no-cache-dir",
                    "--upgrade",
                    str(archive_path),
                ]
            code, out = await self._run_command(cmd, cwd=tmp_dir, env=env)
            if code != 0:
                raise RuntimeError(f"安装新版本包失败：{out or f'退出码 {code}'}")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        installed_static = await self._install_web_static_from_release(repo, tag, static_dir, status)
        if not installed_static:
            raise RuntimeError(f"Release {tag} 缺少预构建前端包 muse-connect-web-static-{tag}.tar.gz。")

    def _schedule_restart(self) -> None:
        callback = self._restart_callback
        if callback is None:
            return
        with suppress(RuntimeError):
            asyncio.get_running_loop().call_later(0.8, callback)

    async def _trigger(
        self, url: str, status: UpdateJobStatus, backup_id: str | None
    ) -> httpx.Response:
        secret = self._settings.update_webhook_secret
        kwargs = self._proxy_manager.httpx_client_kwargs(
            "update_check", target_url=url, timeout=self._timeout
        )
        async with httpx.AsyncClient(**kwargs) as client:
            if self._settings.update_webhook_mode == "watchtower":
                headers = {"Authorization": f"Bearer {secret}"} if secret else {}
                return await client.post(url, headers=headers)
            payload = {
                "event": "muse_connect_update",
                "current_version": __version__,
                "target_version": status.target_version,
                "backup_id": backup_id,
                "timestamp": utc_now().isoformat(),
            }
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if secret:
                digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
                headers["X-MuseConnect-Signature"] = f"sha256={digest}"
            return await client.post(url, content=body, headers=headers)

    def _interval_seconds(self) -> float:
        return max(0.0, float(self._settings.update_check_interval_hours) * 3600.0)

    def start_background_checks(self) -> None:
        interval = self._interval_seconds()
        if self._checker is None or interval <= 0 or self._check_task is not None:
            return
        self._check_task = asyncio.create_task(self._check_loop(interval))

    def stop_background_checks(self) -> None:
        task, self._check_task = self._check_task, None
        if task is not None:
            task.cancel()

    def sync_background_checks(self) -> None:
        if self._interval_seconds() <= 0:
            self.stop_background_checks()
            return
        self.start_background_checks()

    async def _check_loop(self, interval: float | None = None) -> None:
        loop = asyncio.get_running_loop()
        last = loop.time()
        try:
            while True:
                interval = self._interval_seconds()
                if interval <= 0:
                    await asyncio.sleep(1.0)
                    last = loop.time()
                    continue
                remaining = interval - (loop.time() - last)
                if remaining > 0:
                    await asyncio.sleep(min(remaining, 1.0))
                    continue
                try:
                    await self._checker.check()  # type: ignore[union-attr]
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - background loop must survive
                    _LOG.warning("后台更新检查失败（%s）。", type(exc).__name__)
                last = loop.time()
        except asyncio.CancelledError:
            raise
