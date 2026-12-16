"""Phase 3 regression coverage: failover, backups, compat, observability, MCP/tickets."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import stat
import zipfile
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp import types
from mcp.types import Implementation, ServerCapabilities, ToolsCapability
from pydantic import ValidationError

from muse_connect import __version__
from muse_connect.acp import mcp_hub
from muse_connect.acp.mcp_hub import McpHub
from muse_connect.acp.parser import StreamingToolParser
from muse_connect.compat import routes as compat_routes
from muse_connect.compat.schema import estimate_tokens
from muse_connect.config import Settings
from muse_connect.core import updater
from muse_connect.core.updater import BackupManager, OnlineUpdateManager, UpdateChecker
from muse_connect.main import _JsonLogFormatter, _UtcTextFormatter
from muse_connect.muse.quota import decode_quota
from muse_connect.proxy import ProxyManager
from muse_connect.web.auth import StreamTicketStore
from muse_connect.web.update import create_update_router
from tests.test_accounts import HEADERS, login
from tests.test_compat_api import Harness
from tests.test_compat_api import runtime as runtime
from tests.test_router import isolated_settings


def _routing(client: TestClient) -> dict[str, Any]:
    response = client.get("/api/account-routing", headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _write_sqlite(path: Path, rows: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(path))) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS items (name TEXT)")
        connection.execute("DELETE FROM items")
        connection.executemany("INSERT INTO items (name) VALUES (?)", [(row,) for row in rows])
        connection.commit()


def _read_sqlite(path: Path) -> list[str]:
    with closing(sqlite3.connect(str(path))) as connection:
        return [row[0] for row in connection.execute("SELECT name FROM items ORDER BY name")]


# ---------------------------------------------------------------- module 1


def test_routing_failover_validation_persistence_and_pool_prune(tmp_path: Path) -> None:
    from muse_connect.main import build_runtime

    app = build_runtime(isolated_settings(tmp_path, ADMIN_TOKEN="local-test", API_KEYS="k1,k2"))
    with TestClient(app) as client:
        first = login(client, "user-b")
        second = login(client, "user-c")
        initial = _routing(client)
        assert initial["failover"] == {
            "enabled": False,
            "strategy": "priority",
            "pool": [],
            "quota_threshold_percent": 95.0,
        }
        rev = initial["revision"]
        for patch in (
            {"failover": {"enabled": "yes"}},
            {"failover": {"strategy": "random"}},
            {"failover": {"pool": ["missing"]}},
            {"failover": {"quota_threshold_percent": 0}},
            {"failover": {"quota_threshold_percent": 101}},
            {"failover": {"quota_threshold_percent": True}},
            {"failover": {"enabled": True, "unexpected": 1}},
        ):
            assert (
                client.put(
                    "/api/account-routing", headers=HEADERS, json={"revision": rev, **patch}
                ).status_code
                == 400
            )

        saved = client.put(
            "/api/account-routing",
            headers=HEADERS,
            json={
                "revision": rev,
                "failover": {
                    "enabled": True,
                    "strategy": "least_used",
                    "pool": [first, second],
                    "quota_threshold_percent": 88.5,
                },
            },
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["failover"] == {
            "enabled": True,
            "strategy": "least_used",
            "pool": [first, second],
            "quota_threshold_percent": 88.5,
        }
        raw = client.portal.call(app.state.context.store.get_kv, "console:account_routing:v1")
        assert json.loads(raw)["failover"]["strategy"] == "least_used"

        # Omitting failover keeps the saved policy.
        kept = client.put(
            "/api/account-routing",
            headers=HEADERS,
            json={"revision": saved.json()["revision"], "service": first},
        )
        assert kept.status_code == 200, kept.text
        assert kept.json()["failover"]["pool"] == [first, second]

        removed = client.post(f"/api/accounts/{second}/remove", headers=HEADERS)
        assert removed.status_code == 200, removed.text
        assert _routing(client)["failover"]["pool"] == [first]


def test_api_failover_priority_quota_and_activity(tmp_path: Path) -> None:
    from muse_connect.main import build_runtime

    settings = isolated_settings(
        tmp_path, ADMIN_TOKEN="local-test", API_KEYS="fixture-key-a,fixture-key-b"
    )
    app = build_runtime(settings)
    with TestClient(app) as client:
        preferred = login(client, "user-b")
        backup = login(client, "user-c")
        routing = _routing(client)
        slot = routing["keys"][0]["id"]
        saved = client.put(
            "/api/account-routing",
            headers=HEADERS,
            json={
                "revision": routing["revision"],
                "keys": {slot: preferred},
                "failover": {
                    "enabled": True,
                    "strategy": "priority",
                    "pool": [preferred, backup],
                    "quota_threshold_percent": 90.0,
                },
            },
        )
        assert saved.status_code == 200, saved.text

        accounts = app.state.accounts
        records = client.portal.call(accounts._records)
        for key, used in ((preferred, 95), (backup, 20)):
            records[key]["quota"] = decode_quota({"usage": {"percent_used": used}})
            records[key]["quota_vm"] = records[key]["vm_id"]
        client.portal.call(accounts._write, records)

        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer fixture-key-a"},
            json={"model": "muse-main", "messages": [{"role": "user", "content": "fallback"}]},
        )
        assert response.status_code == 200, response.text
        activities = client.get("/api/activities", headers=HEADERS).json()["activities"]
        failover = [
            row
            for row in activities
            if row["kind"] == "system" and row["title"] == "API 账号故障转移"
        ]
        assert len(failover) == 1
        assert failover[0]["metadata"] == {
            "from": preferred,
            "to": backup,
            "strategy": "priority",
        }

        records = client.portal.call(accounts._records)
        for key in (preferred, backup):
            records[key]["quota"] = decode_quota({"usage": {"percent_used": 100}})
            records[key]["quota_vm"] = records[key]["vm_id"]
        client.portal.call(accounts._write, records)
        blocked = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer fixture-key-a"},
            json={"model": "muse-main", "messages": [{"role": "user", "content": "blocked"}]},
        )
        assert blocked.status_code == 503
        assert blocked.json()["error"]["code"] == "account_unavailable"


def test_failover_order_least_used_and_round_robin(tmp_path: Path) -> None:
    from muse_connect.main import build_runtime
    from muse_connect.web.routing import FailoverPolicy

    app = build_runtime(isolated_settings(tmp_path, ADMIN_TOKEN="local-test"))
    manager = app.state.accounts
    preferred, first, second = "preferred", "first", "second"
    records = {
        preferred: {},
        first: {"vm_id": "v1", "quota_vm": "v1", "quota": {"used_percent": 80}},
        second: {"vm_id": "v2", "quota_vm": "v2", "quota": {"used_percent": 10}},
    }
    least = manager._failover_order(
        "owner",
        preferred,
        records,
        FailoverPolicy(enabled=True, strategy="least_used", pool=[first, preferred, second]),
    )
    assert least == [preferred, second, first]
    policy = FailoverPolicy(enabled=True, strategy="round_robin", pool=[first, second])
    assert manager._failover_order("owner", preferred, records, policy) == [
        preferred,
        first,
        second,
    ]
    assert manager._failover_order("owner", preferred, records, policy) == [
        preferred,
        first,
        second,
    ]
    manager._record_failover_selection("owner", preferred, records, policy, first)
    assert manager._failover_order("owner", preferred, records, policy) == [
        preferred,
        second,
        first,
    ]


def test_round_robin_cursor_advances_only_after_fallback(tmp_path: Path) -> None:
    from muse_connect.main import build_runtime

    settings = isolated_settings(
        tmp_path, ADMIN_TOKEN="local-test", API_KEYS="fixture-key-a"
    )
    app = build_runtime(settings)
    with TestClient(app) as client:
        preferred = login(client, "user-b")
        first = login(client, "user-c")
        second = login(client, "user-d")
        routing = _routing(client)
        saved = client.put(
            "/api/account-routing",
            headers=HEADERS,
            json={
                "revision": routing["revision"],
                "keys": {routing["keys"][0]["id"]: preferred},
                "failover": {
                    "enabled": True,
                    "strategy": "round_robin",
                    "pool": [preferred, first, second],
                    "quota_threshold_percent": 90.0,
                },
            },
        )
        assert saved.status_code == 200, saved.text

        accounts = app.state.accounts
        records = client.portal.call(accounts._records)
        for key, used in ((preferred, 10), (first, 20), (second, 30)):
            records[key]["quota"] = decode_quota({"usage": {"percent_used": used}})
            records[key]["quota_vm"] = records[key]["vm_id"]
        client.portal.call(accounts._write, records)

        def call(text: str):
            return client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer fixture-key-a"},
                json={"model": "muse-main", "messages": [{"role": "user", "content": text}]},
            )

        def failovers() -> list[dict[str, Any]]:
            activities = client.get("/api/activities", headers=HEADERS).json()["activities"]
            return [
                row
                for row in activities
                if row["kind"] == "system" and row["title"] == "API 账号故障转移"
            ]

        healthy = call("healthy preferred")
        assert healthy.status_code == 200, healthy.text
        assert failovers() == []

        records = client.portal.call(accounts._records)
        records[preferred]["quota"] = decode_quota({"usage": {"percent_used": 95}})
        records[preferred]["quota_vm"] = records[preferred]["vm_id"]
        client.portal.call(accounts._write, records)

        fallback = call("first fallback")
        assert fallback.status_code == 200, fallback.text
        assert [row["metadata"]["to"] for row in failovers()] == [first]

        fallback = call("second fallback")
        assert fallback.status_code == 200, fallback.text
        assert [row["metadata"]["to"] for row in failovers()] == [first, second]


# ---------------------------------------------------------------- module 2


def _zip_members(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist() if not name.endswith("/")}


def _named_backup(path: Path, stamp: str = "20261215-010203") -> Path:
    target = path.parent / (
        f"museconnect-backup-{stamp}-v0.13.0-{stamp[-6:]}.zip"
    )
    target.write_bytes(path.read_bytes())
    return target


def test_backup_complete_redacted_and_restore_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("ADMIN_TOKEN=fixture\n", encoding="utf-8")
    settings = Settings.model_construct(
        muse_connect_data_dir=tmp_path / "data", muse_connect_mock=True
    )
    data = settings.data_dir
    _write_sqlite(settings.db_path, ["main"])
    _write_sqlite(data / "profiles" / "profile-a" / "muse_connect.db", ["profile-a"])
    (settings.muse_config_dir).mkdir(parents=True, exist_ok=True)
    (settings.muse_config_dir / "cookies.txt").write_text("cookie", encoding="utf-8")
    (settings.muse_config_dir / "profiles.key").write_bytes(b"key")
    (settings.muse_config_dir / "other.txt").write_text("other", encoding="utf-8")
    (data / "acp_threads.json").write_text('{"local": {}}', encoding="utf-8")
    (data / "acp_sessions").mkdir(parents=True)
    (data / "acp_sessions" / "s1.json").write_text("{}", encoding="utf-8")
    (data / "compat_files").mkdir(parents=True)
    (data / "compat_files" / "file-0123456789abcdef01234567.txt").write_text(
        "blob", encoding="utf-8"
    )
    (data / "profiles" / "profile-a" / "media").mkdir(parents=True)
    (data / "profiles" / "profile-a" / "media" / "video.mp4").write_bytes(b"x")

    manager = BackupManager(settings)
    full = manager.create_backup(note="full")
    members = _zip_members(manager.resolve_backup_path(full.backup_id))
    manifest = json.loads(members["manifest.json"])
    assert manifest["include_secrets"] is True and full.include_secrets is True
    assert {
        ".env",
        "muse-cli/cookies.txt",
        "muse-cli/profiles.key",
        "acp_threads.json",
        "acp_sessions/s1.json",
        "compat_files/file-0123456789abcdef01234567.txt",
    } <= members.keys()
    assert not any("media/" in name for name in members)

    redacted = manager.create_backup(note="clean", include_secrets=False)
    redacted_members = _zip_members(manager.resolve_backup_path(redacted.backup_id))
    assert json.loads(redacted_members["manifest.json"])["include_secrets"] is False
    assert redacted.include_secrets is False
    assert not any(
        name in redacted_members
        for name in (".env", "muse-cli/cookies.txt", "muse-cli/profiles.key")
    )
    listed = {item.backup_id: item for item in manager.list_backups()}
    assert listed[full.backup_id].include_secrets is True
    assert listed[redacted.backup_id].include_secrets is False

    legacy_path = _named_backup(manager.resolve_backup_path(redacted.backup_id), "20261215-010204")
    with zipfile.ZipFile(legacy_path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        manifest.pop("include_secrets", None)
        manifest["backup_id"] = legacy_path.name
    legacy_path.unlink()
    with zipfile.ZipFile(legacy_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
    assert {item.backup_id: item for item in manager.list_backups()}[legacy_path.name].include_secrets

    _write_sqlite(settings.db_path, ["mutated"])
    (data / "muse_connect.db-wal").write_bytes(b"wal")
    (data / "muse_connect.db-shm").write_bytes(b"shm")
    (tmp_path / ".env").write_text("ADMIN_TOKEN=changed\n", encoding="utf-8")
    (settings.muse_config_dir / "cookies.txt").write_text("changed", encoding="utf-8")

    result = manager.restore_backup(full.backup_id, create_pre_snapshot=True)
    assert result["ok"] is True and result["backup_id"] == full.backup_id
    assert result["restart_required"] is True and result["restored_files"] > 0
    assert result["pre_backup_id"] and result["pre_backup_id"].startswith("museconnect-backup-")
    assert _read_sqlite(settings.db_path) == ["main"]
    assert _read_sqlite(data / "profiles" / "profile-a" / "muse_connect.db") == ["profile-a"]
    assert not (data / "muse_connect.db-wal").exists()
    assert not (data / "muse_connect.db-shm").exists()
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "ADMIN_TOKEN=fixture\n"
    assert (settings.muse_config_dir / "cookies.txt").read_text(encoding="utf-8") == "cookie"
    assert (data / "acp_threads.json").read_text(encoding="utf-8") == '{"local": {}}'
    assert (data / "compat_files" / "file-0123456789abcdef01234567.txt").read_text() == "blob"
    assert result["pre_backup_id"] in {item.backup_id for item in manager.list_backups()}
    if os.name == "posix":
        assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600
        assert stat.S_IMODE((settings.muse_config_dir / "profiles.key").stat().st_mode) == 0o600


def test_restore_redacted_backup_preserves_live_secrets_and_profile_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = Settings.model_construct(
        muse_connect_data_dir=tmp_path / "data", muse_connect_mock=True
    )
    data = settings.data_dir
    config = settings.muse_config_dir
    config.mkdir(parents=True)
    (config / "cookies.txt").write_text("backup-cookie", encoding="utf-8")
    (config / "profiles.key").write_bytes(b"backup-key")
    (config / "other.txt").write_text("backup-other", encoding="utf-8")
    _write_sqlite(data / "profiles" / "profile-a" / "muse_connect.db", ["profile"])
    media = data / "profiles" / "profile-a" / "media" / "video.mp4"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"backup-media")

    manager = BackupManager(settings)
    backup = manager.create_backup(note="redacted", include_secrets=False)
    members = _zip_members(manager.resolve_backup_path(backup.backup_id))
    assert json.loads(members["manifest.json"])["include_secrets"] is False
    assert "muse-cli/other.txt" in members
    assert not any(name.endswith(("cookies.txt", "profiles.key")) for name in members)

    (config / "cookies.txt").write_text("current-cookie", encoding="utf-8")
    (config / "profiles.key").write_bytes(b"current-key")
    (config / "other.txt").write_text("current-other", encoding="utf-8")
    _write_sqlite(data / "profiles" / "profile-a" / "muse_connect.db", ["changed"])
    media.write_bytes(b"current-media")

    result = manager.restore_backup(backup.backup_id, create_pre_snapshot=False)
    assert result["ok"] is True
    assert (config / "cookies.txt").read_text(encoding="utf-8") == "current-cookie"
    assert (config / "profiles.key").read_bytes() == b"current-key"
    assert (config / "other.txt").read_text(encoding="utf-8") == "backup-other"
    assert _read_sqlite(data / "profiles" / "profile-a" / "muse_connect.db") == ["profile"]
    assert media.read_bytes() == b"current-media"


def test_backup_restore_rejects_unsafe_or_invalid_archives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = Settings.model_construct(
        muse_connect_data_dir=tmp_path / "data", muse_connect_mock=True
    )
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    manager = BackupManager(settings)

    def write(name: str, entries: dict[str, bytes], *, symlink: str | None = None) -> str:
        path = manager.backups_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            for member, data in entries.items():
                archive.writestr(member, data)
            if symlink:
                info = zipfile.ZipInfo(symlink)
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(info, b"target")
        return name

    valid_manifest = json.dumps({"backup_id": "x", "version": "1"}).encode()
    cases = [
        write(
            "museconnect-backup-20260101-000001-v1-aaaaaa.zip",
            {"manifest.json": valid_manifest, "../escape.txt": b"x"},
        ),
        write(
            "museconnect-backup-20260101-000002-v1-bbbbbb.zip",
            {"manifest.json": valid_manifest, "/absolute.txt": b"x"},
        ),
        write(
            "museconnect-backup-20260101-000003-v1-cccccc.zip",
            {"manifest.json": valid_manifest},
            symlink="profiles/link",
        ),
        write(
            "museconnect-backup-20260101-000004-v1-dddddd.zip",
            {"manifest.json": b"not-json"},
        ),
        write(
            "museconnect-backup-20260101-000005-v1-eeeeee.zip",
            {"manifest.json": json.dumps({"version": "1"}).encode()},
        ),
        write(
            "museconnect-backup-20260101-000006-v1-ffffff.zip",
            {"muse_connect.db": b"x"},
        ),
    ]
    before = {item.backup_id for item in manager.list_backups()}
    for backup_id in cases:
        with pytest.raises(ValueError):
            manager.restore_backup(backup_id, create_pre_snapshot=False)
    with pytest.raises(ValueError):
        manager.restore_backup(cases[0], create_pre_snapshot=True)
    assert {item.backup_id for item in manager.list_backups()} == before
    assert not (tmp_path / "escape.txt").exists()

    corrupt = manager.backups_dir / "museconnect-backup-20260101-000007-v1-gggggg.zip"
    corrupt.write_bytes(b"not a zip")
    before = {item.backup_id for item in manager.list_backups()}
    with pytest.raises(ValueError):
        manager.restore_backup(corrupt.name, create_pre_snapshot=False)
    with pytest.raises(ValueError):
        manager.restore_backup(corrupt.name, create_pre_snapshot=True)
    assert {item.backup_id for item in manager.list_backups()} == before

    monkeypatch.setattr(updater, "_MAX_ARCHIVE_BYTES", 16)
    too_big = write(
        "museconnect-backup-20260101-000008-v1-hhhhhh.zip",
        {"manifest.json": valid_manifest, "muse_connect.db": b"x" * 64},
    )
    with pytest.raises(ValueError):
        manager.restore_backup(too_big, create_pre_snapshot=False)


def test_backup_restore_admin_routes(tmp_path: Path) -> None:
    settings = Settings.model_construct(
        muse_connect_data_dir=tmp_path / "data", muse_connect_mock=True
    )
    _write_sqlite(settings.db_path, ["before"])
    manager = OnlineUpdateManager(settings, ProxyManager(settings))
    app = FastAPI()
    app.include_router(
        create_update_router(
            manager,
            UpdateChecker(settings, ProxyManager(settings)),
            lambda: None,
            lambda: None,
        )
    )
    with TestClient(app) as client:
        created = client.post("/api/system/backups", json={"note": "clean", "include_secrets": False})
        assert created.status_code == 200, created.text
        backup = created.json()["backup"]
        assert backup["include_secrets"] is False

        _write_sqlite(settings.db_path, ["after"])
        restored = client.post(f"/api/system/backups/{backup['backup_id']}/restore")
        assert restored.status_code == 200, restored.text
        body = restored.json()
        assert body["ok"] is True and body["pre_backup_id"] and body["restart_required"] is True
        assert _read_sqlite(settings.db_path) == ["before"]

        missing = client.post("/api/system/backups/missing.zip/restore")
        assert missing.status_code == 404
        corrupt = manager.backups.backups_dir / "museconnect-backup-20260101-000009-v1-abcdef.zip"
        corrupt.write_bytes(b"broken")
        invalid = client.post(f"/api/system/backups/{corrupt.name}/restore")
        assert invalid.status_code == 400


# ---------------------------------------------------------------- module 3


def test_structured_output_json_object_and_json_schema(
    runtime: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.replies.append('```json\n{"answer": 1}\n```')
    response = runtime.client.post(
        "/v1/chat/completions",
        json={
            "model": "muse",
            "messages": [{"role": "user", "content": "json"}],
            "response_format": {"type": "json_object"},
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == '{"answer":1}'
    assert "只返回一个合法的 JSON 对象" in runtime.sent[-1][0]

    runtime.replies.extend(["not json", '{"fixed": true}'])
    response = runtime.client.post(
        "/v1/chat/completions",
        json={
            "model": "muse",
            "messages": [{"role": "user", "content": "fix"}],
            "response_format": {"type": "json_object"},
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == '{"fixed":true}'
    assert "结构化输出校验" in runtime.sent[-1][0]

    runtime.replies.extend(["oops", "still oops"])
    failed = runtime.client.post(
        "/v1/chat/completions",
        json={
            "model": "muse",
            "messages": [{"role": "user", "content": "bad"}],
            "response_format": {"type": "json_object"},
        },
    )
    assert failed.status_code == 502
    assert failed.json()["error"]["code"] == "invalid_structured_output"

    schema = {
        "type": "object",
        "properties": {"answer": {"type": "integer"}},
        "required": ["answer"],
        "additionalProperties": False,
    }
    runtime.replies.append('{"answer": 2}')
    response = runtime.client.post(
        "/v1/chat/completions",
        json={
            "model": "muse",
            "messages": [{"role": "user", "content": "schema"}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "answer", "schema": schema},
            },
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == '{"answer":2}'
    assert "JSON Schema（answer）" in runtime.sent[-1][0]

    runtime.replies.extend(['{"answer": "wrong"}', '{"answer": 3}'])
    response = runtime.client.post(
        "/v1/responses",
        json={
            "model": "muse",
            "input": "responses schema",
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "answer",
                    "schema": schema,
                }
            },
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["output"][0]["content"][0]["text"] == '{"answer":3}'

    invalid = runtime.client.post(
        "/v1/chat/completions",
        json={
            "model": "muse",
            "messages": [{"role": "user", "content": "x"}],
            "response_format": {"type": "nope"},
        },
    )
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "invalid_response_format"
    invalid_schema = runtime.client.post(
        "/v1/chat/completions",
        json={
            "model": "muse",
            "messages": [{"role": "user", "content": "x"}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "bad", "schema": {"type": "nope"}},
            },
        },
    )
    assert invalid_schema.status_code == 400


def test_token_estimation_counts_cjk_separately() -> None:
    assert estimate_tokens(8) == 2
    assert estimate_tokens("abcdefgh") == 2
    assert estimate_tokens("你好世界") == 3
    assert estimate_tokens("hello world") == 3
    assert estimate_tokens("中文" * 10) > estimate_tokens("abcdefghijklmnopqrst")


def test_parser_skips_tool_examples_inside_markdown_fences() -> None:
    text = (
        '示例：\n```xml\n<muse_tool name="fake">{"x": 1}</muse_tool>\n```\n'
        '~~~\n<muse_tool name="tilde">{"x": 2}</muse_tool>\n~~~\n'
        '真实调用：<muse_tool name="real">{"ok": true}</muse_tool>结束'
    )
    parser = StreamingToolParser()
    visible: list[str] = []
    calls = []
    for char in text:
        chunk = parser.feed(char)
        visible.append(chunk.visible_text)
        calls.extend(chunk.tool_calls)
    flushed = parser.flush()
    visible.append(flushed.visible_text)
    assert [call.name for call in calls] == ["real"]
    assert calls[0].arguments == {"ok": True}
    output = "".join(visible)
    assert '<muse_tool name="fake">' in output and '<muse_tool name="tilde">' in output
    assert "```" in output and "~~~" in output
    assert output.endswith("结束")


def test_parser_keeps_long_fence_open_over_nested_triple_and_tool_example() -> None:
    text = (
        '````markdown\n```python\nprint("example")\n```\n'
        '<muse_tool name="fake">{"x": 1}</muse_tool>\n````\n'
        '真实调用：<muse_tool name="real">{"ok": true}</muse_tool>结束'
    )
    parser = StreamingToolParser()
    visible: list[str] = []
    calls = []
    for char in text:
        chunk = parser.feed(char)
        visible.append(chunk.visible_text)
        calls.extend(chunk.tool_calls)
    visible.append(parser.flush().visible_text)
    assert [call.name for call in calls] == ["real"]
    assert calls[0].arguments == {"ok": True}
    output = "".join(visible)
    assert '<muse_tool name="fake">' in output
    assert output.count("````") == 2
    assert output.endswith("结束")


@pytest.mark.parametrize(
    ("suffix", "mime"), [("mp3", "audio/mpeg"), ("ogg", "audio/ogg"), ("wav", "audio/wav")]
)
def test_audio_speech_endpoint_formats_and_validation(
    runtime: Harness, monkeypatch: pytest.MonkeyPatch, suffix: str, mime: str
) -> None:
    calls: list[tuple[str, str | None, str, Path]] = []

    async def synthesize(
        text: str, directory: Path, *, voice: str | None = None, fmt: str = "mp3"
    ) -> Path:
        path = directory / f"out.{fmt}"
        path.write_bytes(b"audio-data")
        calls.append((text, voice, fmt, path))
        return path

    monkeypatch.setattr(runtime.context.tts, "is_configured", lambda: True)
    monkeypatch.setattr(runtime.context.tts, "synthesize", synthesize)
    response = runtime.client.post(
        "/v1/audio/speech",
        headers={"Authorization": "Bearer fixture-api-one"},
        json={
            "model": "tts-1",
            "input": "你好",
            "voice": "alloy",
            "response_format": suffix,
        },
    )
    assert response.status_code == 200, response.text
    assert response.content == b"audio-data"
    assert response.headers["content-type"].startswith(mime)
    assert calls[0][:3] == ("你好", "alloy", suffix)
    assert not calls[0][3].exists()

    for payload in (
        {"model": "tts-1", "input": ""},
        {"model": "tts-1", "input": "x" * 4097},
        {"model": "tts-1", "input": "hi", "response_format": "flac"},
    ):
        bad = runtime.client.post(
            "/v1/audio/speech",
            headers={"Authorization": "Bearer fixture-api-one"},
            json=payload,
        )
        assert bad.status_code == 400
    monkeypatch.setattr(runtime.context.tts, "is_configured", lambda: False)
    off = runtime.client.post(
        "/v1/audio/speech",
        headers={"Authorization": "Bearer fixture-api-one"},
        json={"model": "tts-1", "input": "hi"},
    )
    assert off.status_code == 503 and off.json()["error"]["code"] == "tts_not_configured"


def test_audio_transcriptions_endpoint_and_limits(
    runtime: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[Path, str | None, str | None]] = []

    async def transcribe(
        path: Path, *, model: str | None = None, language: str | None = None
    ) -> str:
        seen.append((path, model, language))
        assert path.read_bytes() == b"audio-data"
        return "转写文本"

    monkeypatch.setattr(runtime.context.stt, "is_configured", lambda: True)
    monkeypatch.setattr(runtime.context.stt, "transcribe", transcribe)
    response = runtime.client.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": "Bearer fixture-api-one"},
        files={"file": ("clip.wav", b"audio-data", "audio/wav")},
        data={"model": "whisper-x", "language": "en"},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"text": "转写文本"}
    assert seen[0][1:] == ("whisper-x", "en")
    assert not seen[0][0].exists()

    monkeypatch.setattr(compat_routes, "_AUDIO_MAX_FILE_BYTES", 8)
    oversized = runtime.client.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": "Bearer fixture-api-one"},
        files={"file": ("clip.wav", b"x" * 9, "audio/wav")},
        data={"model": "whisper-x"},
    )
    assert oversized.status_code == 413

    monkeypatch.setattr(runtime.context.stt, "is_configured", lambda: False)
    off = runtime.client.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": "Bearer fixture-api-one"},
        files={"file": ("clip.wav", b"audio-data", "audio/wav")},
        data={"model": "whisper-x"},
    )
    assert off.status_code == 503 and off.json()["error"]["code"] == "stt_not_configured"
    status = runtime.client.get("/api/compat/status").json()
    assert "/v1/audio/transcriptions" in status["endpoints"]
    assert "/v1/audio/speech" in status["endpoints"]


# ---------------------------------------------------------------- module 4


def test_readyz_metrics_and_log_formatters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from muse_connect.main import build_runtime

    settings = isolated_settings(tmp_path, ADMIN_TOKEN="local-test")
    app = build_runtime(settings)
    with TestClient(app) as client:
        ready = client.get("/readyz")
        assert ready.status_code == 200
        assert ready.json() == {"ok": True, "db": "ok", "version": __version__}

        store = app.state.context.store
        original_ping = store.ping

        async def broken() -> None:
            raise RuntimeError("db down")

        monkeypatch.setattr(store, "ping", broken)
        failed = client.get("/readyz")
        assert failed.status_code == 503
        assert failed.json() == {"ok": False, "db": "error"}
        monkeypatch.setattr(store, "ping", original_ping)

        assert client.post("/api/accounts/default/quota", headers=HEADERS).is_success
        assert client.get("/metrics").status_code == 401
        response = client.get("/metrics", headers=HEADERS)
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/plain; version=0.0.4; charset=utf-8"
        text = response.text
        for metric in (
            "muse_connect_uptime_seconds",
            "muse_connect_gateway_connected",
            "muse_connect_gateway_authenticated",
            "muse_connect_channel_enabled",
            "muse_connect_channel_connected",
            "muse_connect_accounts_total",
            "muse_connect_accounts_expired",
            "muse_connect_account_quota_used_percent",
            "muse_connect_watcher_watched_sessions",
            "muse_connect_watcher_forwarded_total",
            "muse_connect_compat_requests_total",
            "muse_connect_compat_active_requests",
            "muse_connect_compat_errors_total",
            "muse_connect_compat_rate_limited_total",
            "muse_connect_pending_approvals",
            "muse_connect_active_bindings",
        ):
            assert f"# TYPE {metric} " in text
        assert 'muse_connect_channel_enabled{channel="qq"}' in text
        assert 'muse_connect_account_quota_used_percent{account="default"} 34.0' in text

        record = logging.LogRecord(
            "muse.test", logging.WARNING, __file__, 1, "hello %s", ("world",), None
        )
        payload = _JsonLogFormatter().format(record)
        assert "\n" not in payload
        decoded = json.loads(payload)
        assert decoded["level"] == "WARNING" and decoded["logger"] == "muse.test"
        assert decoded["message"] == "hello world" and decoded["timestamp"].endswith("Z")
        rendered = _UtcTextFormatter("%(asctime)s %(levelname)s %(name)s %(message)s").format(record)
        assert rendered.startswith(decoded["timestamp"])
        assert "WARNING muse.test hello world" in rendered


def test_log_format_setting(tmp_path: Path) -> None:
    assert isolated_settings(tmp_path, MUSE_LOG_FORMAT="json").muse_log_format == "json"
    assert isolated_settings(tmp_path).muse_log_format == "text"
    assert isolated_settings(tmp_path, MUSE_LOG_FORMAT="json").model_dump()["muse_log_format"] == "json"
    with pytest.raises(ValidationError):
        isolated_settings(tmp_path, MUSE_LOG_FORMAT="yaml")


# ---------------------------------------------------------------- module 5


def test_stream_ticket_store_expiry_scope_and_capacity() -> None:
    now = [100.0]
    store = StreamTicketStore(ttl_seconds=60.0, max_entries=2, clock=lambda: now[0])
    one_time = store.issue(scope="backup_download", one_time=True)
    assert store.verify(one_time, scope="stream") is False
    assert store.verify(one_time, scope="backup_download") is True
    assert store.verify(one_time, scope="backup_download") is False

    reusable = store.issue(scope="stream", one_time=False)
    assert store.verify(reusable, scope="stream") is True
    assert store.verify(reusable, scope="stream") is True
    extra = store.issue(scope="stream")
    assert len(store._tickets) <= 2
    now[0] += 61
    assert store.verify(extra, scope="stream") is False
    assert store.verify(reusable, scope="stream") is False
    assert len(store._tickets) == 0


def test_stream_ticket_api_and_backup_download_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from muse_connect.main import build_runtime

    settings = isolated_settings(tmp_path, ADMIN_TOKEN="local-test")
    app = build_runtime(settings)
    with TestClient(app) as client:
        assert client.post("/api/auth/stream-ticket", json={}).status_code == 401
        invalid = client.post(
            "/api/auth/stream-ticket",
            headers=HEADERS,
            json={"scope": "other"},
        )
        assert invalid.status_code == 400
        bad_one_time = client.post(
            "/api/auth/stream-ticket",
            headers=HEADERS,
            json={"one_time": "yes"},
        )
        assert bad_one_time.status_code == 400

        created = client.post(
            "/api/system/backups",
            headers=HEADERS,
            json={"note": "ticket", "include_secrets": False},
        )
        assert created.status_code == 200, created.text
        backup_id = created.json()["backup"]["backup_id"]
        path = f"/api/system/backups/{backup_id}/download"
        assert client.get(path).status_code == 401
        assert client.get(path, params={"token": "local-test"}).status_code == 200
        assert client.get(path, headers=HEADERS).status_code == 200

        issued = client.post(
            "/api/auth/stream-ticket",
            headers=HEADERS,
            json={"scope": "backup_download", "one_time": True},
        )
        assert issued.status_code == 200
        payload = issued.json()
        assert payload["expires_in"] == 60 and payload["ticket"]
        assert client.get(path, params={"ticket": payload["ticket"]}).status_code == 200
        assert client.get(path, params={"ticket": payload["ticket"]}).status_code == 401

        stream_scope = client.post(
            "/api/auth/stream-ticket",
            headers=HEADERS,
            json={"scope": "stream", "one_time": True},
        ).json()["ticket"]
        assert client.get(path, params={"ticket": stream_scope}).status_code == 401
        media = app.state.context.settings.media_dir / "fixture.txt"
        media.write_text("media", encoding="utf-8")
        assert client.get("/api/media/fixture.txt", params={"ticket": stream_scope}).status_code == 200


def _mcp_initialize(*, tools: bool = False):
    return types.InitializeResult(
        protocolVersion="2025-03-26",
        serverInfo=Implementation(name="mock", version="1"),
        capabilities=ServerCapabilities(tools=ToolsCapability() if tools else None),
    )


async def test_mcp_hub_connects_concurrently_and_isolates_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = 0
    both = asyncio.Event()

    @asynccontextmanager
    async def stdio(params):
        yield params.command, object()

    class Session:
        def __init__(self, read, write):
            self.command = read

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def initialize(self):
            nonlocal started
            if self.command == "slow":
                await asyncio.sleep(5)
            else:
                started += 1
                if started == 2:
                    both.set()
                await asyncio.wait_for(both.wait(), timeout=1)
            return _mcp_initialize()

        async def list_tools(self, *, params):
            return types.ListToolsResult(tools=[])

    monkeypatch.setattr(mcp_hub, "stdio_client", stdio)
    monkeypatch.setattr(mcp_hub, "ClientSession", Session)
    hub = McpHub(connect_timeout_sec=1.0)
    try:
        status = await hub.connect_servers(
            [
                {"name": "a", "command": "a"},
                {"name": "b", "command": "b"},
                {"name": "slow", "command": "slow"},
            ]
        )
        assert status["a"]["connected"] and status["b"]["connected"]
        assert not status["slow"]["connected"] and "timed out" in status["slow"]["error"]
    finally:
        await hub.close()


async def test_mcp_hub_proxy_policy_and_reconnect_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[dict[str, Any]] = []

    class DummyClient:
        def __init__(self, **kwargs):
            captured.append(kwargs)
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

    def make_client(**kwargs):
        return DummyClient(**kwargs)

    @asynccontextmanager
    async def http_transport(url, *, http_client):
        yield object(), object(), lambda: None

    class HttpSession:
        def __init__(self, read, write):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def initialize(self):
            return _mcp_initialize()

    monkeypatch.setattr(mcp_hub.httpx, "AsyncClient", make_client)
    monkeypatch.setattr(mcp_hub, "streamable_http_client", http_transport)
    monkeypatch.setattr(mcp_hub, "ClientSession", HttpSession)
    proxy_settings = isolated_settings(
        tmp_path,
        HTTP_PROXY="http://proxy.example:8080",
        MUSE_PROXY="http://proxy.example:8080",
        PROXY_ENABLED=True,
    )
    manager = ProxyManager(proxy_settings)
    hub = McpHub(proxy_manager=manager)
    try:
        status = await hub.connect_servers(
            [{"name": "remote", "type": "http", "url": "http://mcp.example/mcp"}]
        )
        assert status["remote"]["connected"]
        assert captured[0]["proxy"] == "http://proxy.example:8080"
        assert captured[0]["trust_env"] is False
    finally:
        await hub.close()

    blocked_settings = isolated_settings(
        tmp_path / "blocked", PROXY_ENABLED=True, PROXY_ONLY=True
    )
    blocked = McpHub(proxy_manager=ProxyManager(blocked_settings))
    try:
        status = await blocked.connect_servers(
            [{"name": "remote", "type": "http", "url": "http://mcp.example/mcp"}]
        )
        assert not status["remote"]["connected"]
        assert "仅走代理" in (status["remote"]["error"] or "")
    finally:
        await blocked.close()

    created: list[Any] = []
    calls = 0

    @asynccontextmanager
    async def reconnect_stdio(params):
        yield params.command, object()

    class ReconnectSession:
        def __init__(self, read, write):
            created.append(self)
            self.command = read

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def initialize(self):
            return _mcp_initialize(tools=True)

        async def list_tools(self, *, params):
            return types.ListToolsResult(
                tools=[types.Tool(name="ping", inputSchema={"type": "object"})]
            )

        async def call_tool(self, name, *, arguments):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConnectionError("transport closed")
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="pong")]
            )

    monkeypatch.setattr(mcp_hub, "stdio_client", reconnect_stdio)
    monkeypatch.setattr(mcp_hub, "ClientSession", ReconnectSession)
    retry_hub = McpHub(connect_timeout_sec=1.0, call_timeout_sec=1.0)
    try:
        status = await retry_hub.connect_servers([{"name": "local", "command": "local"}])
        assert status["local"]["connected"]
        result = await retry_hub.call_tool("mcp__local__ping", {})
        assert result.ok and result.output == "pong"
        assert calls == 2 and len(created) >= 2
    finally:
        await retry_hub.close()
