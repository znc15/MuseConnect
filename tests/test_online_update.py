"""Online updates, hot backups, maintenance helpers and the admin routes."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import os
import sqlite3
import stat
import tarfile
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.datastructures import Headers, UploadFile

from muse_connect.channels.base import ChannelRegistry
from muse_connect.config import Settings
from muse_connect.core import updater
from muse_connect.core.maintenance import cleanup_expired_media, save_uploads_checked
from muse_connect.core.settings_manager import RuntimeSettingsManager
from muse_connect.core.updater import (
    BackupManager,
    OnlineUpdateManager,
    UpdateBusyError,
    UpdateChecker,
    _extract_static_tarball,
    detect_deploy_mode,
    detect_update_strategy,
    upgrade_command,
)
from muse_connect.models import AttachmentKind, UpdateCheckResult, UpdateJobStatus
from muse_connect.proxy import ProxyManager
from muse_connect.store import StateStore
from muse_connect.web.update import _update_events, create_update_router


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings.model_construct(muse_connect_data_dir=tmp_path / "data", muse_connect_mock=True)


@pytest.fixture
async def store(settings: Settings):
    state = StateStore(settings.db_path)
    await state.initialize()
    try:
        yield state
    finally:
        await state.close()


def _mock_http(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> list[httpx.Request]:
    requests: list[httpx.Request] = []
    client_type = httpx.AsyncClient

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return client_type(transport=httpx.MockTransport(record), **kwargs)

    monkeypatch.setattr(updater.httpx, "AsyncClient", client)
    return requests


def test_new_settings_defaults_and_backups_dir(settings: Settings) -> None:
    assert settings.update_channel == "stable"
    assert settings.update_github_token == "" and "update_github_token" not in repr(settings)
    assert settings.update_check_interval_hours == 6
    assert settings.update_webhook_mode == "watchtower"
    assert settings.update_backup_keep == 5
    assert settings.media_retention_hours == 72
    assert settings.upload_max_file_bytes == 52428800
    assert settings.upload_max_files == 10
    assert settings.backups_dir == settings.data_dir / "backups"


@pytest.mark.parametrize(
    ("value", "expected"),
    [("docker", "docker"), ("git_source", "git_source"), ("pip", "pip")],
)
def test_detect_deploy_mode_honors_override(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: str
) -> None:
    monkeypatch.setenv("MUSE_CONNECT_DEPLOY_MODE", value)
    assert detect_deploy_mode() == expected
    assert (
        upgrade_command(expected)
        == {
            "docker": "docker compose pull && docker compose up -d",
            "git_source": "git pull origin main && uv sync && cd web && npm ci && npm run build",
            "pip": "pip install -U muse-connect",
        }[expected]
    )


def test_detect_deploy_mode_falls_back_to_repository_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("MUSE_CONNECT_DEPLOY_MODE", raising=False)
    root = tmp_path / "source"
    root.mkdir()
    monkeypatch.setattr(updater, "_project_root", lambda: root)
    exists = Path.exists
    markers = {"/.dockerenv", "/run/.containerenv"}
    monkeypatch.setattr(
        updater.Path,
        "exists",
        lambda self: False if str(self) in markers else exists(self),
    )
    assert detect_deploy_mode() == "pip"

    (root / ".git").mkdir()
    assert detect_deploy_mode() == "git_source"


async def test_update_section_validates_choices_ranges_and_webhook_url(
    settings: Settings, store: StateStore
) -> None:
    manager = RuntimeSettingsManager(settings)
    view, changed = await manager.update(
        store,
        {
            "update": {
                "channel": "prerelease",
                "check_interval_hours": 12,
                "backup_keep": 3,
                "webhook_mode": "custom_post",
                "webhook_url": "https://updates.example.com/hook",
                "github_token": "ghp_fixture",
                "webhook_secret": "hook_fixture",
            }
        },
    )
    assert changed == ["update"]
    section = view["update"]
    assert section["channel"] == "prerelease"
    assert section["check_interval_hours"] == 12 and section["backup_keep"] == 3
    assert section["github_token"] != "ghp_fixture" and section["has_github_token"] is True
    assert section["webhook_secret"] != "hook_fixture" and section["has_webhook_secret"] is True
    assert "ghp_fixture" not in json.dumps(view)

    with pytest.raises(ValueError, match="update.webhook_url"):
        await manager.update(store, {"update": {"webhook_url": "ftp://updates"}})
    with pytest.raises(ValueError, match="update.channel"):
        await manager.update(store, {"update": {"channel": "nightly"}})
    with pytest.raises(ValueError, match="update.check_interval_hours"):
        await manager.update(store, {"update": {"check_interval_hours": 200}})

    cleared, changed = await manager.update(
        store, {"update": {"clear_github_token": True, "clear_webhook_secret": True}}
    )
    assert changed == ["update"] and settings.update_github_token == ""
    assert cleared["update"]["has_github_token"] is False
    assert cleared["update"]["has_webhook_secret"] is False


def test_api_tool_repeat_limit_is_range_checked(settings: Settings) -> None:
    from muse_connect.core.settings_manager import _validate_value

    assert _validate_value("api_tool_repeat_limit", 20) == 20
    with pytest.raises(ValueError, match="api.tool_repeat_limit"):
        _validate_value("api_tool_repeat_limit", 21)


async def test_update_checker_prerelease_channel_auth_and_assets(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(updater, "__version__", "0.9.2")
    monkeypatch.setenv("MUSE_CONNECT_DEPLOY_MODE", "docker")
    settings.update_channel = "prerelease"
    settings.update_github_token = "ghp_token"
    settings.update_webhook_url = "http://muse-updater:8080/v1/update"
    url = "https://api.github.com/repos/znc15/MuseConnect/releases?per_page=10"

    def github(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == url
        assert request.headers["Authorization"] == "Bearer ghp_token"
        return httpx.Response(
            200,
            headers={"etag": 'W/"v2"'},
            json=[
                {"tag_name": "v0.9.5-draft", "draft": True},
                {
                    "tag_name": "v0.9.5-rc1",
                    "name": "预发布",
                    "html_url": "https://example.test/rc1",
                    "published_at": "2026-12-10T00:00:00Z",
                    "body": "候选版本",
                    "assets": [
                        {"name": "web.tar.gz", "size": 2048, "browser_download_url": "https://x/1"},
                        {"size": 3},
                    ],
                },
            ],
        )

    requests = _mock_http(monkeypatch, github)
    result = await UpdateChecker(settings, ProxyManager(settings)).check(force=True)
    assert len(requests) == 1
    assert (result.channel, result.deploy_mode) == ("prerelease", "docker")
    assert result.latest_version == "0.9.5-rc1" and result.has_update is True
    assert result.webhook_configured is True and result.webhook_mode == "watchtower"
    assert result.upgrade_command == "docker compose pull && docker compose up -d"
    assert [asset.name for asset in result.assets] == ["web.tar.gz"]
    assert result.assets[0].size == 2048 and result.assets[0].download_url == "https://x/1"


async def test_update_checker_etag_revalidation_skips_quota(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [100.0]
    monkeypatch.setattr(updater, "monotonic", lambda: clock[0])
    seen_etags: list[str | None] = []

    def github(request: httpx.Request) -> httpx.Response:
        etag = request.headers.get("if-none-match")
        seen_etags.append(etag)
        if etag == 'W/"abc"':
            return httpx.Response(304)
        return httpx.Response(200, headers={"etag": 'W/"abc"'}, json={"tag_name": "v9.9.9"})

    _mock_http(monkeypatch, github)
    checker = UpdateChecker(settings, ProxyManager(settings), cache_ttl_sec=10)
    first = await checker.check()
    assert first.latest_version == "9.9.9"
    clock[0] += 20
    second = await checker.check()
    assert second.latest_version == "9.9.9"
    assert seen_etags == [None, 'W/"abc"']
    # A forced check ignores the validator and fetches again.
    clock[0] += 20
    await checker.check(force=True)
    assert seen_etags[-1] is None


def test_build_about_info_reports_update_state(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MUSE_CONNECT_DEPLOY_MODE", "docker")
    settings.update_channel = "prerelease"
    settings.update_webhook_url = "http://muse-updater:8080/v1/update"
    channels = ChannelRegistry()
    about = UpdateChecker(settings, ProxyManager(settings)).build_about_info(
        started_at=datetime.now(UTC), channels=channels
    )
    assert about.deploy_mode == "docker"
    assert about.update_channel == "prerelease"
    assert about.webhook_configured is True


def _write_sqlite(path: Path, rows: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(path)) as conn:
        conn.execute("create table if not exists items (name text)")
        conn.executemany("insert into items (name) values (?)", [(row,) for row in rows])
        conn.commit()


def _read_archive(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def test_backup_manager_hot_copies_sqlite_and_skips_media(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("ADMIN_TOKEN=fixture\n", encoding="utf-8")
    data_dir = settings.data_dir
    _write_sqlite(settings.db_path, ["main-1", "main-2"])
    _write_sqlite(data_dir / "profiles" / "profile-a" / "muse_connect.db", ["profile-a"])
    (settings.muse_config_dir).mkdir(parents=True, exist_ok=True)
    (settings.muse_config_dir / "profiles.key").write_bytes(b"key-material")
    (data_dir / "profiles" / "profile-a" / "media").mkdir(parents=True)
    (data_dir / "profiles" / "profile-a" / "media" / "video.mp4").write_bytes(b"x" * 4096)
    (data_dir / "profiles" / "profile-a" / "notes.json").write_text("{}", encoding="utf-8")

    # An uncommitted writer must not leak into the hot backup.
    writer = sqlite3.connect(str(settings.db_path), isolation_level=None)
    writer.execute("begin")
    writer.execute("insert into items (name) values ('uncommitted')")
    try:
        backup = BackupManager(settings).create_backup(note="回归测试")
    finally:
        writer.execute("rollback")
        writer.close()

    assert backup.backup_id == backup.filename
    assert backup.filename.startswith("museconnect-backup-")
    assert backup.filename.endswith(".zip")
    path = BackupManager(settings).resolve_backup_path(backup.backup_id)
    members = _read_archive(path)
    manifest = json.loads(members["manifest.json"])
    assert manifest["backup_id"] == backup.backup_id
    assert manifest["note"] == "回归测试" and manifest["version"] == updater.__version__
    assert manifest["deploy_mode"] in {"docker", "git_source", "pip"}
    assert "muse_connect.db" in members and "profiles/profile-a/muse_connect.db" in members
    assert "muse-cli/profiles.key" in members and ".env" in members
    assert "profiles/profile-a/notes.json" in members
    assert not any("media/" in name for name in members)
    assert backup.size_bytes == path.stat().st_size
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    with sqlite3.connect(":memory:") as conn:
        conn.deserialize(members["muse_connect.db"])
        names = [row[0] for row in conn.execute("select name from items order by name")]
    assert names == ["main-1", "main-2"]


def test_backup_listing_resolution_deletion_and_retention(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_sqlite(settings.db_path, ["row"])
    monkeypatch.chdir(settings.data_dir)
    settings.update_backup_keep = 2
    manager = BackupManager(settings)
    created = [manager.create_backup(f"note-{index}") for index in range(3)]

    listed = manager.list_backups()
    assert len(listed) == 2
    assert {info.backup_id for info in listed} <= {info.backup_id for info in created}
    assert all(info.size_bytes > 0 for info in listed)

    with pytest.raises(ValueError):
        manager.resolve_backup_path("../muse_connect.db")
    with pytest.raises(ValueError):
        manager.resolve_backup_path("museconnect-backup-../../etc/passwd.zip")
    with pytest.raises(FileNotFoundError):
        manager.resolve_backup_path("museconnect-backup-20260101-000000-v0.9.2-abcdef.zip")
    assert manager.delete_backup("../evil.zip") is False

    victim = listed[0].backup_id
    assert manager.delete_backup(victim) is True
    assert manager.delete_backup(victim) is False
    assert len(manager.list_backups()) == 1


async def test_online_update_requires_webhook(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MUSE_CONNECT_DEPLOY_MODE", "docker")
    manager = OnlineUpdateManager(settings, ProxyManager(settings))
    status = await manager.start_update("0.10.0")
    assert status.state == "failed"
    assert status.deploy_mode == "docker"
    assert "UPDATE_WEBHOOK_URL" in (status.error or "")
    assert "docker compose pull" in (status.error or "")
    assert status.backup_id is None and manager.status.state == "failed"
    assert manager.backups.list_backups() == []


async def test_online_update_watchtower_flow_publishes_sse(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MUSE_CONNECT_DEPLOY_MODE", "docker")
    settings.update_webhook_url = "http://muse-updater:8080/v1/update"
    settings.update_webhook_secret = "fixture-secret"
    _write_sqlite(settings.db_path, ["row"])
    manager = OnlineUpdateManager(settings, ProxyManager(settings))
    queue = manager.subscribe()

    def hook(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "http://muse-updater:8080/v1/update"
        assert request.headers["Authorization"] == "Bearer fixture-secret"
        assert request.content == b""
        return httpx.Response(200)

    _mock_http(monkeypatch, hook)
    status = await manager.start_update("0.10.0")
    states = []
    while not queue.empty():
        states.append(queue.get_nowait().state)
    manager.unsubscribe(queue)

    assert status.state == "waiting_restart"
    assert status.message == "已触发在线更新，正在等待容器重启并加载新版本。"
    assert status.target_version == "0.10.0" and status.finished_at is not None
    assert status.backup_id is not None
    assert [info.backup_id for info in manager.backups.list_backups()] == [status.backup_id]
    assert states[0] == "preflight" and states[-1] == "waiting_restart"
    assert {"backing_up", "triggering"} <= set(states)


async def test_online_update_custom_post_signs_payload(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MUSE_CONNECT_DEPLOY_MODE", "git_source")
    settings.update_webhook_url = "https://updates.example.com/hook"
    settings.update_webhook_secret = "signing-key"
    settings.update_webhook_mode = "custom_post"
    manager = OnlineUpdateManager(settings, ProxyManager(settings))
    captured: dict[str, bytes] = {}

    def hook(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        signature = request.headers["X-MuseConnect-Signature"]
        expected = hmac.new(b"signing-key", request.content, hashlib.sha256).hexdigest()
        assert signature == f"sha256={expected}"
        assert request.headers["Content-Type"] == "application/json"
        return httpx.Response(202)

    _mock_http(monkeypatch, hook)
    status = await manager.start_update("0.10.0", create_backup=False)
    payload = json.loads(captured["body"])
    assert status.state == "waiting_restart" and status.backup_id is None
    assert payload["event"] == "muse_connect_update"
    assert payload["current_version"] == updater.__version__
    assert payload["target_version"] == "0.10.0" and payload["backup_id"] is None
    assert datetime.fromisoformat(payload["timestamp"]).tzinfo is not None


async def test_online_update_reports_trigger_failure_and_busy_state(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.update_webhook_url = "http://muse-updater:8080/v1/update"
    manager = OnlineUpdateManager(settings, ProxyManager(settings))
    _mock_http(monkeypatch, lambda request: httpx.Response(500))
    status = await manager.start_update(create_backup=False)
    assert status.state == "failed"
    assert status.error == "触发更新失败：更新服务返回 HTTP 500。"
    assert any("HTTP 500" in line for line in status.logs)

    settings.update_webhook_url = "ftp://invalid"
    invalid = await manager.start_update(create_backup=False)
    assert invalid.state == "failed" and "地址无效" in (invalid.error or "")

    manager._status.state = "triggering"
    with pytest.raises(UpdateBusyError):
        await manager.start_update()


async def test_background_checks_follow_runtime_interval_changes(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[bool] = []

    class Checker:
        async def check(self, *, force: bool = False, channel: Any = None) -> UpdateCheckResult:
            calls.append(force)
            return UpdateCheckResult(current_version="0.9.2")

    settings.update_check_interval_hours = 1
    manager = OnlineUpdateManager(settings, ProxyManager(settings), checker=Checker())
    intervals = iter((0.01, 0.01, 0.01, 0.01, 0.01, 0.01, 0.01, 0.01, 0.01, 0.01))
    monkeypatch.setattr(manager, "_interval_seconds", lambda: next(intervals, 0.01))
    manager.start_background_checks()
    try:
        await asyncio.sleep(0.08)
    finally:
        manager.stop_background_checks()
    assert calls

    settings.update_check_interval_hours = 0
    paused = OnlineUpdateManager(settings, ProxyManager(settings), checker=Checker())
    paused.start_background_checks()
    assert paused._check_task is None


async def test_background_checks_honor_interval(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[bool] = []

    class Checker:
        async def check(self, *, force: bool = False, channel: Any = None) -> UpdateCheckResult:
            calls.append(force)
            return UpdateCheckResult(current_version="0.9.2")

    settings.update_check_interval_hours = 0
    manager = OnlineUpdateManager(settings, ProxyManager(settings), checker=Checker())
    manager.start_background_checks()
    assert manager._check_task is None

    settings.update_check_interval_hours = 1
    manager.start_background_checks()
    assert manager._check_task is not None
    manager.stop_background_checks()
    assert manager._check_task is None

    settings.update_check_interval_hours = 0
    manager.sync_background_checks()
    assert manager._check_task is None
    settings.update_check_interval_hours = 2
    manager.sync_background_checks()
    assert manager._check_task is not None
    manager.stop_background_checks()
    assert manager._check_task is None


async def test_update_download_rejects_untrusted_redirect(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = OnlineUpdateManager(settings, ProxyManager(settings))

    def github(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(
                302,
                headers={"location": "https://evil.example/archive.tar.gz"},
            )
        return httpx.Response(404)

    _mock_http(monkeypatch, github)
    with pytest.raises(ValueError, match="重定向目标不受信任"):
        await manager._download_bytes("https://api.github.com/repos/a/b/tarball/v1")


@pytest.mark.parametrize(
    "location",
    ["http://169.254.169.254/latest/meta-data/", "http://127.0.0.1/private"],
)
async def test_update_download_rejects_redirect_to_private_or_metadata_address(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    manager = OnlineUpdateManager(settings, ProxyManager(settings))

    def github(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(302, headers={"location": location})
        pytest.fail(f"redirect to {location} should be blocked before download")

    _mock_http(monkeypatch, github)
    with pytest.raises(ValueError, match="重定向目标不受信任"):
        await manager._download_bytes("https://api.github.com/repos/a/b/tarball/v1")


async def test_update_download_strips_authorization_across_hosts_and_re_resolves_proxy(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = OnlineUpdateManager(settings, ProxyManager(settings))
    proxy_targets: list[str | None] = []
    original_kwargs = manager._proxy_manager.httpx_client_kwargs

    def spy(scope: str, *, target_url: str | None = None, **kwargs):
        proxy_targets.append(target_url)
        return original_kwargs(scope, target_url=target_url, **kwargs)

    monkeypatch.setattr(manager._proxy_manager, "httpx_client_kwargs", spy)
    seen: dict[str, httpx.Headers] = {}

    def github(request: httpx.Request) -> httpx.Response:
        seen[request.url.host] = request.headers
        if request.url.host == "api.github.com":
            return httpx.Response(
                302,
                headers={"location": "https://objects.githubusercontent.com/release.tar.gz"},
            )
        return httpx.Response(200, content=b"payload")

    _mock_http(monkeypatch, github)
    assert (
        await manager._download_bytes(
            "https://api.github.com/repos/a/b/tarball/v1",
            headers={"Authorization": "Bearer secret-token", "User-Agent": "test"},
        )
        == b"payload"
    )
    assert seen["api.github.com"]["authorization"] == "Bearer secret-token"
    assert "authorization" not in seen["objects.githubusercontent.com"]
    assert seen["objects.githubusercontent.com"]["user-agent"] == "test"
    assert proxy_targets[0] == "https://api.github.com/repos/a/b/tarball/v1"
    assert proxy_targets[1] == "https://objects.githubusercontent.com/release.tar.gz"


async def test_update_download_allows_github_redirect_hosts(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = OnlineUpdateManager(settings, ProxyManager(settings))
    seen: list[str] = []

    def allowed(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "api.github.com":
            return httpx.Response(
                302,
                headers={
                    "location": "https://objects.githubusercontent.com/release.tar.gz"
                },
            )
        return httpx.Response(200, content=b"payload")

    _mock_http(monkeypatch, allowed)
    assert (
        await manager._download_bytes("https://api.github.com/repos/a/b/tarball/v1")
        == b"payload"
    )
    assert any("objects.githubusercontent.com" in url for url in seen)


async def test_static_update_requires_valid_checksum_entry(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    venv_dir = tmp_path / "venv"
    venv_dir.mkdir()
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("old", encoding="utf-8")
    monkeypatch.setenv("MUSE_CONNECT_DEPLOY_MODE", "docker")
    monkeypatch.setenv("MUSE_CONNECT_SELF_UPDATE_DIR", str(venv_dir))
    monkeypatch.setattr(updater, "_static_dir", lambda: static_dir)
    monkeypatch.setattr(updater.shutil, "which", lambda name: None)
    static_tar = _make_tar_gz({"index.html": b"unsigned-ui"})
    source_tar = _make_tar_gz({"MuseConnect/pyproject.toml": b"x"})

    def github(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/tarball/v0.10.2"):
            return httpx.Response(200, content=source_tar)
        if url.endswith("/releases/tags/v0.10.2"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v0.10.2",
                    "assets": [
                        {
                            "name": "muse-connect-web-static-v0.10.2.tar.gz",
                            "size": len(static_tar),
                            "browser_download_url": "https://cdn.example.test/static.tar.gz",
                        }
                    ],
                },
            )
        if url.endswith("/static.tar.gz"):
            return httpx.Response(200, content=static_tar)
        return httpx.Response(404)

    _mock_http(monkeypatch, github)
    manager = OnlineUpdateManager(settings, ProxyManager(settings))
    monkeypatch.setattr(manager, "_run_command", AsyncMock(return_value=(0, "")))
    status = await manager.start_update("0.10.2", create_backup=False)
    assert status.state == "failed"
    assert "SHA256SUMS" in (status.error or "")
    assert (static_dir / "index.html").read_text(encoding="utf-8") == "old"


def test_cleanup_expired_media_recurses_into_legacy_subdirectories(tmp_path: Path) -> None:
    media = tmp_path / "media"
    nested = media / "line"
    nested.mkdir(parents=True)
    old = nested / "old.png"
    fresh = nested / "fresh.png"
    pinned = nested / "pinned.png"
    for path in (old, fresh, pinned):
        path.write_bytes(b"x")
    stale = (datetime.now(UTC) - timedelta(hours=100)).timestamp()
    os.utime(old, (stale, stale))
    os.utime(pinned, (stale, stale))

    assert cleanup_expired_media(media, retention_hours=24, protected_names={"pinned.png"}) == 1
    assert not old.exists() and fresh.exists() and pinned.exists()
    assert nested.is_dir()


async def test_media_cleanup_once_covers_account_profiles(tmp_path: Path) -> None:
    from muse_connect.web.app import _cleanup_media_once

    settings = Settings.model_construct(
        muse_connect_data_dir=tmp_path / "data",
        media_retention_hours=24,
        muse_connect_mock=False,
    )
    primary = settings.media_dir
    profile_media = settings.data_dir / "profiles" / "profile-a" / "media"
    for directory in (primary, profile_media):
        directory.mkdir(parents=True, exist_ok=True)
        old = directory / "old.png"
        old.write_bytes(b"x")
        stale = (datetime.now(UTC) - timedelta(hours=100)).timestamp()
        os.utime(old, (stale, stale))
    assert await _cleanup_media_once(settings) == 2
    assert not (primary / "old.png").exists()
    assert not (profile_media / "old.png").exists()


def test_cleanup_expired_media_honors_retention_and_protection(tmp_path: Path) -> None:
    media = tmp_path / "media"
    media.mkdir()
    old = media / "old.png"
    fresh = media / "fresh.png"
    pinned = media / "pinned.png"
    for path in (old, fresh, pinned):
        path.write_bytes(b"x")
    stale = (datetime.now(UTC) - timedelta(hours=100)).timestamp()
    os.utime(old, (stale, stale))
    os.utime(pinned, (stale, stale))

    assert cleanup_expired_media(media, retention_hours=72, protected_names={"pinned.png"}) == 1
    assert not old.exists() and fresh.exists() and pinned.exists()
    assert cleanup_expired_media(media, retention_hours=0) == 0
    assert cleanup_expired_media(tmp_path / "missing", retention_hours=72) == 0


def _upload(name: str, data: bytes, content_type: str = "text/plain") -> UploadFile:
    return UploadFile(
        file=io.BytesIO(data),
        size=len(data),
        filename=name,
        headers=Headers({"content-type": content_type}),
    )


def test_save_uploads_checked_enforces_limits_and_cleans_up(tmp_path: Path) -> None:
    directory = tmp_path / "media"
    saved = save_uploads_checked(
        [_upload("a.png", b"a" * 10, "image/png"), _upload("../b.txt", b"bb")],
        directory,
        max_file_bytes=1024,
        max_files=3,
    )
    assert [item.kind for item in saved] == [AttachmentKind.IMAGE, AttachmentKind.FILE]
    assert [item.filename for item in saved] == ["a.png", "b.txt"]
    assert [item.size_bytes for item in saved] == [10, 2]
    assert len(list(directory.iterdir())) == 2

    with pytest.raises(HTTPException) as too_many:
        save_uploads_checked(
            [_upload("x", b"1") for _ in range(3)],
            directory,
            max_file_bytes=1024,
            max_files=2,
        )
    assert too_many.value.status_code == 400

    before = len(list(directory.iterdir()))
    with pytest.raises(HTTPException) as too_big:
        save_uploads_checked(
            [_upload("small.txt", b"ok"), _upload("big.bin", b"x" * 64)],
            directory,
            max_file_bytes=16,
            max_files=5,
        )
    assert too_big.value.status_code == 413
    assert len(list(directory.iterdir())) == before


def _client(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Any, Any]:
    monkeypatch.chdir(settings.data_dir)
    settings.update_webhook_url = "http://muse-updater:8080/v1/update"

    def hook(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    _mock_http(monkeypatch, hook)
    manager = OnlineUpdateManager(settings, ProxyManager(settings))
    seen_channels: list[str | None] = []

    class Checker:
        async def check(self, *, force: bool = False, channel: Any = None) -> UpdateCheckResult:
            seen_channels.append(channel)
            return UpdateCheckResult(current_version="0.9.2", channel=channel or "stable")

    app = FastAPI()
    app.include_router(
        create_update_router(
            manager,
            Checker(),  # type: ignore[arg-type]
            lambda: None,
            lambda: None,
        )
    )
    return TestClient(app), manager, seen_channels


def test_admin_routes_cover_status_apply_backups_and_update_check(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_sqlite(settings.db_path, ["row"])
    client, manager, seen_channels = _client(settings, monkeypatch)

    assert client.get("/api/system/update/status").json()["state"] == "idle"

    created = client.post("/api/system/backups", json={"note": "手动"})
    assert created.status_code == 200
    backup = created.json()["backup"]
    assert backup["note"] == "手动" and backup["filename"] == backup["backup_id"]

    listed = client.get("/api/system/backups").json()["backups"]
    assert [item["backup_id"] for item in listed] == [backup["backup_id"]]

    download = client.get(f"/api/system/backups/{backup['backup_id']}/download")
    assert download.status_code == 200 and download.content[:2] == b"PK"
    assert "attachment" in download.headers["content-disposition"]
    assert download.headers["cache-control"] == "private, no-store"
    assert download.headers["referrer-policy"] == "no-referrer"
    assert download.headers["x-content-type-options"] == "nosniff"

    assert client.get("/api/system/backups/missing.zip/download").status_code == 404
    assert client.delete(f"/api/system/backups/{backup['backup_id']}").json() == {
        "ok": True,
        "backup_id": backup["backup_id"],
    }
    assert client.delete(f"/api/system/backups/{backup['backup_id']}").status_code == 404

    applied = client.post("/api/system/update/apply", json={"target_version": "0.10.0"})
    assert applied.status_code == 200
    assert applied.json()["state"] == "waiting_restart"
    assert applied.json()["backup_id"] is not None

    manager._status.state = "triggering"
    busy = client.post("/api/system/update/apply", json={})
    assert busy.status_code == 409

    monkeypatch.setenv("MUSE_CONNECT_DEPLOY_MODE", "pip")
    checked = client.get("/api/system/update-check?channel=prerelease").json()
    assert checked["channel"] == "prerelease"
    assert seen_channels == ["prerelease"]


async def test_update_events_stream_starts_with_current_status(settings: Settings) -> None:
    manager = OnlineUpdateManager(settings, ProxyManager(settings))
    stream = _update_events(manager)
    chunk = await anext(stream)
    await stream.aclose()
    assert chunk.startswith("event: update_status\ndata: ")
    payload = chunk.split("data: ", 1)[1].strip()
    assert UpdateJobStatus.model_validate_json(payload).state == "idle"
    assert manager._subscribers == set()


async def test_online_update_proxy_only_failure_is_readable(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.update_webhook_url = "https://updates.example.com/hook"
    settings.proxy_only = True
    monkeypatch.setattr(
        updater.httpx,
        "AsyncClient",
        lambda **kwargs: pytest.fail("proxy-only mode must not open a direct client"),
    )
    manager = OnlineUpdateManager(settings, ProxyManager(settings))
    status = await manager.start_update(create_backup=False)
    assert status.state == "failed"
    assert "仅走代理" in (status.error or "")


def _make_tar_gz(entries: dict[str, bytes], *, symlink: tuple[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        if symlink is not None:
            link = tarfile.TarInfo(name=symlink[0])
            link.type = tarfile.SYMTYPE
            link.linkname = symlink[1]
            tar.addfile(link)
    return buf.getvalue()


def test_detect_update_strategy_covers_all_modes(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    monkeypatch.setattr(updater, "_project_root", lambda: repo)
    monkeypatch.setattr(updater, "_static_dir", lambda: static_dir)
    monkeypatch.delenv("MUSE_CONNECT_SELF_UPDATE_DIR", raising=False)

    monkeypatch.setattr(updater.shutil, "which", lambda name: "/usr/bin/git" if name == "git" else None)
    assert detect_update_strategy(settings, "git_source") == "git_self"
    assert detect_update_strategy(settings, "pip") == "pip_self"
    assert detect_update_strategy(settings, "docker") == "manual"

    venv_dir = tmp_path / "venv"
    venv_dir.mkdir()
    monkeypatch.setenv("MUSE_CONNECT_SELF_UPDATE_DIR", str(venv_dir))
    assert detect_update_strategy(settings, "docker") == "docker_self"

    settings.update_webhook_url = "http://muse-updater:8080/v1/update"
    assert detect_update_strategy(settings, "git_source") == "webhook"
    assert detect_update_strategy(settings, "docker") == "webhook"


def test_extract_static_tarball_verifies_sha256_and_blocks_traversal(tmp_path: Path) -> None:
    dest = tmp_path / "static"
    dest.mkdir()
    (dest / "index.html").write_text("old", encoding="utf-8")

    good = _make_tar_gz({"index.html": b"<h1>v0.10.2</h1>", "assets/app.js": b"console.log(1)"})
    digest = hashlib.sha256(good).hexdigest()

    with pytest.raises(ValueError, match="SHA-256"):
        _extract_static_tarball(good, dest, expected_sha256="0" * 64)
    assert (dest / "index.html").read_text(encoding="utf-8") == "old"

    evil_path = _make_tar_gz({"../escape.txt": b"boom", "index.html": b"ok"})
    with pytest.raises(ValueError, match="路径越界"):
        _extract_static_tarball(evil_path, dest)

    evil_link = _make_tar_gz({"index.html": b"ok"}, symlink=("assets/pwn", "/etc/passwd"))
    with pytest.raises(ValueError, match="不安全条目"):
        _extract_static_tarball(evil_link, dest)

    missing_index = _make_tar_gz({"assets/app.js": b"x"})
    with pytest.raises(ValueError, match="缺少 index.html"):
        _extract_static_tarball(missing_index, dest)

    _extract_static_tarball(good, dest, expected_sha256=digest)
    assert (dest / "index.html").read_bytes() == b"<h1>v0.10.2</h1>"
    assert (dest / "assets" / "app.js").read_bytes() == b"console.log(1)"


async def test_git_self_update_rejects_dirty_tree_and_applies_clean_release(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MUSE_CONNECT_DEPLOY_MODE", "git_source")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "uv.lock").write_text("", encoding="utf-8")
    static_dir = repo / "src" / "muse_connect" / "web" / "static"
    static_dir.mkdir(parents=True)
    (static_dir / "index.html").write_text("old-ui", encoding="utf-8")
    _write_sqlite(settings.db_path, ["row"])

    monkeypatch.setattr(updater, "_project_root", lambda: repo)
    monkeypatch.setattr(updater, "_static_dir", lambda: static_dir)
    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in {"git", "uv"} else None,
    )

    static_tar = _make_tar_gz({"index.html": b"new-ui-0.10.2"})
    sha_text = f"{hashlib.sha256(static_tar).hexdigest()}  muse-connect-web-static-v0.10.2.tar.gz\n"

    def github(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/releases/tags/v0.10.2"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v0.10.2",
                    "assets": [
                        {
                            "name": "muse-connect-web-static-v0.10.2.tar.gz",
                            "size": len(static_tar),
                            "browser_download_url": "https://cdn.example.test/static.tar.gz",
                        },
                        {
                            "name": "SHA256SUMS",
                            "size": len(sha_text),
                            "browser_download_url": "https://cdn.example.test/SHA256SUMS",
                        },
                    ],
                },
            )
        if url.endswith("/static.tar.gz"):
            return httpx.Response(200, content=static_tar)
        if url.endswith("/SHA256SUMS"):
            return httpx.Response(200, text=sha_text)
        return httpx.Response(404)

    _mock_http(monkeypatch, github)
    restarted: list[bool] = []
    manager = OnlineUpdateManager(
        settings, ProxyManager(settings), restart_callback=lambda: restarted.append(True)
    )

    # Dirty tree must fail in preflight without creating a backup.
    async def dirty_cmd(args: list[str], **kwargs: Any) -> tuple[int, str]:
        if args[1:3] == ["status", "--porcelain"]:
            return 0, " M src/muse_connect/config.py"
        return 0, ""

    monkeypatch.setattr(manager, "_run_command", dirty_cmd)
    dirty_status = await manager.start_update("0.10.2")
    assert dirty_status.state == "failed"
    assert "未提交修改" in (dirty_status.error or "")
    assert dirty_status.backup_id is None and manager.backups.list_backups() == []

    # Invalid version string is rejected before any command runs.
    bad_ver = await manager.start_update("--evil")
    assert bad_ver.state == "failed" and "版本号格式无效" in (bad_ver.error or "")

    # Clean tree runs full git self-update + backup + verified static swap + restart scheduling.
    commands: list[list[str]] = []

    async def clean_cmd(args: list[str], **kwargs: Any) -> tuple[int, str]:
        commands.append(args)
        if args[1:3] == ["symbolic-ref", "--quiet"]:
            return 0, "main"
        return 0, ""

    monkeypatch.setattr(manager, "_run_command", clean_cmd)
    scheduled: list[Callable[[], None]] = []
    monkeypatch.setattr(manager, "_schedule_restart", lambda: scheduled.append(lambda: restarted.append(True)))
    ok_status = await manager.start_update("0.10.2")
    assert ok_status.state == "waiting_restart"
    assert ok_status.target_version == "0.10.2"
    assert ok_status.backup_id is not None
    assert (static_dir / "index.html").read_bytes() == b"new-ui-0.10.2"
    assert any(cmd[1:3] == ["fetch", "origin"] for cmd in commands)
    assert any(cmd[1:3] == ["merge", "--ff-only"] for cmd in commands)
    assert any(cmd[1:3] == ["sync", "--frozen"] for cmd in commands)
    assert len(scheduled) == 1


async def test_package_self_update_installs_archive_and_static_assets(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    venv_dir = tmp_path / "venv"
    venv_dir.mkdir()
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("old", encoding="utf-8")
    monkeypatch.setenv("MUSE_CONNECT_DEPLOY_MODE", "docker")
    monkeypatch.setenv("MUSE_CONNECT_SELF_UPDATE_DIR", str(venv_dir))
    monkeypatch.setattr(updater, "_static_dir", lambda: static_dir)
    monkeypatch.setattr(updater.shutil, "which", lambda name: None)
    settings.update_github_token = "ghp_secret"

    static_tar = _make_tar_gz({"index.html": b"docker-ui-0.10.2"})
    sha_text = f"{hashlib.sha256(static_tar).hexdigest()}  muse-connect-web-static-v0.10.2.tar.gz\n"
    source_tar = _make_tar_gz({"MuseConnect-0.10.2/pyproject.toml": b"[project]\nname='muse-connect'\n"})

    def github(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/tarball/v0.10.2"):
            assert request.headers["Authorization"] == "Bearer ghp_secret"
            return httpx.Response(200, content=source_tar)
        if url.endswith("/releases/tags/v0.10.2"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v0.10.2",
                    "assets": [
                        {
                            "name": "muse-connect-web-static-v0.10.2.tar.gz",
                            "size": len(static_tar),
                            "browser_download_url": "https://cdn.example.test/static.tar.gz",
                        },
                        {
                            "name": "SHA256SUMS",
                            "size": len(sha_text),
                            "browser_download_url": "https://cdn.example.test/SHA256SUMS",
                        },
                    ],
                },
            )
        if url.endswith("/static.tar.gz"):
            return httpx.Response(200, content=static_tar)
        if url.endswith("/SHA256SUMS"):
            return httpx.Response(200, text=sha_text)
        return httpx.Response(404)

    _mock_http(monkeypatch, github)
    manager = OnlineUpdateManager(settings, ProxyManager(settings))
    installed_cmds: list[list[str]] = []

    async def fake_pip(args: list[str], **kwargs: Any) -> tuple[int, str]:
        installed_cmds.append(args)
        assert Path(args[-1]).is_file()
        return 0, "Successfully installed muse-connect-0.10.2"

    monkeypatch.setattr(manager, "_run_command", fake_pip)
    restarts: list[bool] = []
    monkeypatch.setattr(manager, "_schedule_restart", lambda: restarts.append(True))

    status = await manager.start_update("v0.10.2", create_backup=False)
    assert status.state == "waiting_restart"
    assert status.target_version == "0.10.2"
    assert len(installed_cmds) == 1 and installed_cmds[0][1:4] == ["-m", "pip", "install"]
    assert (static_dir / "index.html").read_bytes() == b"docker-ui-0.10.2"
    assert restarts == [True]
