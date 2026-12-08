"""Describe this instance and look up its latest GitHub release."""

from __future__ import annotations

import re
import shutil
import sys
from datetime import datetime
from importlib import metadata
from time import monotonic

import httpx

from muse_connect import __version__
from muse_connect.channels.base import ChannelRegistry
from muse_connect.config import Settings
from muse_connect.models import AboutInfo, UpdateCheckResult, utc_now
from muse_connect.proxy import ProxyManager, ProxyRequiredError

_VERSION_PATTERN = re.compile(
    r"[vV]?(?P<core>[0-9]+(?:\.[0-9]+)*)"
    r"(?P<prerelease>-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)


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

    async def check(self, *, force: bool = False) -> UpdateCheckResult:
        repo = self._settings.update_check_repo
        if (
            not force
            and self._cached_result is not None
            and repo == self._cached_repo
            and monotonic() - self._cached_at < self._cache_ttl_sec
        ):
            return self._cached_result
        result = await self._fetch_latest(repo)
        self._cached_result = result
        self._cached_at = monotonic()
        self._cached_repo = repo
        return result

    async def _fetch_latest(self, repo: str) -> UpdateCheckResult:
        url = f"https://api.github.com/repos/{repo}/releases/latest"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"MuseConnect/{__version__}",
        }
        try:
            kwargs = self._proxy_manager.httpx_client_kwargs(
                "update_check", target_url=url, timeout=15.0
            )
            async with httpx.AsyncClient(**kwargs) as client:
                response = await client.get(url, headers=headers)
            if response.status_code == 404:
                return UpdateCheckResult(
                    current_version=__version__, error="仓库尚未发布 Release。"
                )
            response.raise_for_status()
            release = response.json()
            if not isinstance(release, dict):
                raise ValueError("GitHub 返回的 Release 数据须为对象。")
            tag = release.get("tag_name")
            if not isinstance(tag, str) or not (tag := tag.strip()):
                raise ValueError("GitHub 返回的 Release 缺少 tag_name。")
            notes = release.get("body")
            if notes is not None and not isinstance(notes, str):
                raise ValueError("GitHub 返回的 Release 正文格式无效。")
            latest = tag[1:] if tag.startswith(("v", "V")) else tag
            return UpdateCheckResult(
                current_version=__version__,
                latest_version=latest,
                has_update=is_newer_version(latest, __version__),
                release_url=release.get("html_url") or "",
                release_name=release.get("name") or "",
                published_at=release.get("published_at"),
                release_notes=(notes or "")[:6000],
            )
        except ProxyRequiredError as exc:
            error = str(exc)
        except httpx.HTTPStatusError as exc:
            error = f"检查更新失败：GitHub 返回 HTTP {exc.response.status_code}。"
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
            error = f"检查更新失败：{str(exc) or type(exc).__name__}"
        return UpdateCheckResult(current_version=__version__, error=error)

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
        )
