"""Describe this instance, check GitHub releases, and run online updates."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import datetime
from importlib import metadata
from pathlib import Path
from time import monotonic
from typing import Any, cast
from urllib.parse import urlsplit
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


def _parse_version(raw: str) -> tuple[tuple[int, ...], bool] | None:
    match = _VERSION_PATTERN.fullmatch(raw.strip())
    if match is None:
        return None
    try:
        core = tuple(int(part) for part in match["core"].split("."))
    except ValueError:
        return None
    return core, match["prerelease"] is None


def parse_semver(raw: str) -> tuple[int, ...]:
    """Return the numeric core of a release tag."""
    version = _parse_version(raw)
    return version[0] if version else (0, 0, 0)


def is_newer_version(latest: str, current: str) -> bool:
    latest_version, current_version = _parse_version(latest), _parse_version(current)
    if latest_version is None or current_version is None:
        return False
    latest_core, latest_stable = latest_version
    current_core, current_stable = current_version
    width = max(len(latest_core), len(current_core))
    return (latest_core + (0,) * (width - len(latest_core)), latest_stable) > (
        current_core + (0,) * (width - len(current_core)),
        current_stable,
    )


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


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


def upgrade_command(deploy_mode: DeployMode) -> str:
    return _UPGRADE_COMMANDS[deploy_mode]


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
        return result.model_copy(
            update={
                "channel": channel,
                "deploy_mode": mode,
                "webhook_configured": bool(self._settings.update_webhook_url.strip()),
                "webhook_mode": self._settings.update_webhook_mode,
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
            deploy_mode=detect_deploy_mode(),
            update_channel=self._settings.update_channel,
            webhook_configured=bool(self._settings.update_webhook_url.strip()),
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

    def _add_tree(self, archive: zipfile.ZipFile, root: Path, prefix: str) -> None:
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
                if filename.endswith(_BACKUP_SUFFIXES) or filename.startswith(".hotcopy-"):
                    continue
                path = base / filename
                try:
                    archive.write(path, (Path(prefix) / path.relative_to(root)).as_posix())
                except OSError:
                    continue

    def create_backup(self, note: str = "") -> BackupInfo:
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
                self._add_tree(archive, settings.muse_config_dir, "muse-cli")
                self._add_tree(archive, data_dir / "profiles", "profiles")
                env_file = Path.cwd() / ".env"
                if env_file.is_file():
                    archive.write(env_file, ".env")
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
        )
        self.prune(protect=filename)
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

    def prune(self, *, protect: str | None = None) -> int:
        keep = self._settings.update_backup_keep
        backups = [info for info in self.list_backups() if info.backup_id != protect]
        removed = 0
        for info in backups[max(0, keep - (1 if protect else 0)) :]:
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


class UpdateBusyError(RuntimeError):
    """Raised when an online update is already in progress."""


class OnlineUpdateManager:
    """Run hot backups and trigger the configured updater webhook."""

    def __init__(
        self,
        settings: Settings,
        proxy_manager: ProxyManager,
        *,
        checker: UpdateChecker | None = None,
        backups: BackupManager | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._settings = settings
        self._proxy_manager = proxy_manager
        self._checker = checker
        self._backups = backups or BackupManager(settings)
        self._timeout = timeout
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
        self, target_version: str | None = None, create_backup: bool = True
    ) -> UpdateJobStatus:
        if self._running or self._status.state in _ACTIVE_STATES:
            raise UpdateBusyError("已有更新任务正在执行，请等待完成。")
        # Set synchronously: no await between the guard and the claim.
        self._running = True
        try:
            return await self._run(target_version, create_backup)
        finally:
            self._running = False

    async def _run(self, target_version: str | None, create_backup: bool) -> UpdateJobStatus:
        mode = detect_deploy_mode()
        status = UpdateJobStatus(
            state="preflight",
            deploy_mode=mode,
            target_version=target_version,
            started_at=utc_now(),
            message="正在检查更新条件。",
        )
        status.logs.append(f"部署方式：{mode}。")
        self._status = status
        self._publish()

        webhook_url = self._settings.update_webhook_url.strip()
        if not webhook_url:
            return self._fail(
                "未配置更新 Webhook。请先设置 UPDATE_WEBHOOK_URL（Docker 推荐叠加 "
                "docker-compose.updater.yml 使用 Watchtower HTTP API），或手动执行："
                f"{upgrade_command(mode)}",
                status=status,
            )
        if not _is_http_url(webhook_url):
            return self._fail(
                "更新 Webhook 地址无效，请配置为 http:// 或 https:// 地址。", status=status
            )

        backup_id: str | None = None
        if create_backup:
            status.state = "backing_up"
            status.message = "正在创建热备份。"
            self._publish()
            try:
                backup = await asyncio.to_thread(
                    self._backups.create_backup,
                    f"更新至 {target_version or 'latest'} 前自动备份",
                )
            except Exception as exc:  # noqa: BLE001 - surface any backup failure to the UI
                return self._fail(
                    f"自动备份失败，已终止更新：{str(exc) or type(exc).__name__}", status=status
                )
            backup_id = backup.backup_id
            status.backup_id = backup_id
            status.logs.append(f"备份完成：{backup_id}。")
            self._publish()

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

    async def _check_loop(self, interval: float) -> None:
        try:
            while True:
                try:
                    await self._checker.check()  # type: ignore[union-attr]
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - background loop must survive
                    _LOG.warning("后台更新检查失败（%s）。", type(exc).__name__)
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise
