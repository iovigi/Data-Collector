"""Dynamic source settings, scoped file operations and credential persistence."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import fakeredis
import mongomock
import pytest
from data_collector.app import create_app
from data_collector.config import Settings
from data_collector.domain.data_sources import LocalFileSource
from data_collector.infrastructure.source_registry import SourceRegistry, resolve_credential


def test_startup_imports_managed_mongo_uri_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MONGODB_URI", raising=False)
    monkeypatch.delenv("MONGODB_DB", raising=False)
    config = tmp_path / ".env"
    config.write_text(
        "MONGODB_URI=mongodb://user:import-secret@initial.example.test/\n"
        "MONGODB_DB=existing_catalog\n"
        "JWT_SECRET_KEY=disposable-persistent-mongo-test-key\n",
        encoding="utf-8",
    )
    store = tmp_path / "sources.sqlite"
    mongo = mongomock.MongoClient()
    mongo.existing_catalog.records.insert_one({"_id": "existing"})
    redis = fakeredis.FakeRedis()
    monkeypatch.setattr(
        "data_collector.infrastructure.mongo.MongoClient", lambda *args, **kwargs: mongo
    )

    def start() -> tuple[Settings, SourceRegistry]:
        settings = Settings(app_env="test", source_config_db=str(store), _env_file=config)
        app = create_app(settings, redis_client=redis)
        container = app.extensions["container"]
        assert container.mongo.db.records.find_one({"_id": "existing"}) is not None
        return container.settings, SourceRegistry(settings)

    active, registry = start()
    imported = active.mongodb_uri
    assert imported == "mongodb://user:import-secret@initial.example.test/"
    assert registry.mongo_override() == imported
    assert b"import-secret" not in store.read_bytes()

    current_env_uri = "mongodb://changed.example.test/"
    monkeypatch.setenv("MONGODB_URI", current_env_uri)
    assert start()[0].mongodb_uri == imported

    staged = "mongodb://staged.example.test/"
    registry.set_mongo_override(staged)
    assert start()[0].mongodb_uri == staged

    registry.set_mongo_override(None)
    active, registry = start()
    assert active.mongodb_uri == current_env_uri
    assert registry.mongo_override() is None


def test_startup_import_preserves_a_concurrent_mongo_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        app_env="test",
        jwt_secret_key="disposable-persistent-mongo-test-key",
        source_config_db=str(tmp_path / "sources.sqlite"),
    )
    starting = SourceRegistry(settings)
    administrator = SourceRegistry(settings)
    staged = "mongodb://staged.example.test/"
    store = starting._store

    def save_during_startup(*args: Any, **kwargs: Any) -> None:
        administrator.set_mongo_override(staged)
        store(*args, **kwargs)

    monkeypatch.setattr(starting, "_store", save_during_startup)
    assert starting.initialize_mongo() == staged


def test_startup_with_an_ephemeral_key_leaves_the_uri_in_environment(tmp_path: Path) -> None:
    settings = Settings(
        app_env="test",
        jwt_secret_key="",
        source_config_key="",
        source_config_db=str(tmp_path / "sources.sqlite"),
    )
    registry = SourceRegistry(settings)
    assert registry.initialize_mongo() is None
    assert not registry.path.exists()


def test_configured_source_file_with_restart_and_legacy_fallback(tmp_path: Path) -> None:
    settings = Settings(
        app_env="test",
        jwt_secret_key="disposable-dynamic-source-test-signing-key",
        source_config_db=str(tmp_path / "sources.sqlite"),
        collection_source_file_root=str(tmp_path / "files"),
        source_connection_hosts=["db.example.test"],
    )
    mongo = mongomock.MongoClient()
    redis = fakeredis.FakeRedis()
    app = create_app(settings, mongo_client=mongo, redis_client=redis)
    container = app.extensions["container"]
    client = app.test_client()

    def register(email: str) -> tuple[str, dict[str, str]]:
        password = "DisposableDataSource2026!"
        user = container.auth_service.register_user(email, password)
        token = client.post(
            "/api/v1/auth/login", json={"email": email, "password": password}
        ).get_json()["access_token"]
        return user["id"], {"Authorization": f"Bearer {token}"}

    _, owner = register("owner@example.test")
    viewer_id, viewer = register("viewer@example.test")
    _, outsider = register("outsider@example.test")
    workspace = client.post(
        "/api/v1/workspaces", headers=owner, json={"slug": "sources-dynamic", "name": "Sources"}
    ).get_json()
    wid = workspace["id"]
    container.workspaces.set_membership(wid, viewer_id, "viewer")
    pat_route = f"/api/v1/workspaces/{wid}/mcp/tokens"
    requested = {"name": "Source manager", "scopes": ["records:read", "sources:manage"]}
    assert client.post(pat_route, headers=viewer, json=requested).status_code == 403
    pat = client.post(pat_route, headers=owner, json=requested)
    assert pat.status_code == 201
    assert "sources:manage" in pat.get_json()["scopes"]
    root = f"/api/v1/workspaces/{wid}/sources"
    assert client.get(root, headers=owner).get_json() == {"items": []}
    assert not (tmp_path / "sources.sqlite").exists()

    definition = {
        "kind": "local_file",
        "name": "CSV",
        "path": f"{wid}/input.csv",
        "format": "csv",
        "writable": True,
    }
    uri = f"{root}/csv"
    assert client.put(uri, headers=viewer, json={"definition": definition}).status_code == 403
    assert (
        client.put(
            uri,
            headers=owner,
            json={
                "definition": {**definition, "path": f"{wid}/../elsewhere.csv"},
            },
        ).status_code
        == 422
    )
    assert client.put(uri, headers=owner, json={"definition": definition}).status_code == 200
    assert client.get(root, headers=outsider).status_code == 404
    content = base64.b64encode(b"id,name\n1,Test\n").decode()
    assert (
        client.post(uri + "/file", headers=viewer, json={"content_base64": content}).status_code
        == 403
    )
    assert (
        client.post(uri + "/file", headers=owner, json={"content_base64": content}).status_code
        == 201
    )
    assert (
        client.post(uri + "/file", headers=owner, json={"content_base64": content}).status_code
        == 409
    )
    assert client.get(uri + "/rows", headers=viewer).get_json()["items"] == [
        {"id": "1", "name": "Test"}
    ]

    db_uri = "postgresql://example:secret-marker@db.example.test/source"
    sql = {"kind": "postgresql", "name": "SQL", "table": "feed", "key": "id"}
    rejected = client.put(
        root + "/pg",
        headers=owner,
        json={
            "definition": sql,
            "credentials": {"dsn_env": "postgresql://user@untrusted.test/source"},
        },
    )
    assert rejected.status_code == 422
    accepted = client.put(
        root + "/pg",
        headers=owner,
        json={
            "definition": sql,
            "credentials": {"dsn_env": db_uri},
        },
    )
    assert accepted.status_code == 200
    assert "secret-marker" not in accepted.get_data(as_text=True)
    assert b"secret-marker" not in (tmp_path / "sources.sqlite").read_bytes()
    assert (
        client.put(
            root + "/pg",
            headers=owner,
            json={
                "definition": {**sql, "name": "Renamed"},
            },
        ).status_code
        == 200
    )

    registry = SourceRegistry(settings)
    saved: Any = registry.get(wid, "pg")
    assert saved.name == "Renamed"
    assert resolve_credential(saved.dsn_env) is None
    with registry.activate(wid, "pg", saved):
        assert resolve_credential(saved.dsn_env) == db_uri
    assert resolve_credential(saved.dsn_env) is None
    restarted = create_app(settings, mongo_client=mongo, redis_client=redis).test_client()
    assert restarted.get(uri + "/file", headers=owner).get_json()["content_base64"] == content
    settings.collection_sources["csv"] = LocalFileSource(
        kind="local_file",
        workspace_id=wid,
        name="Environment CSV",
        path=f"{wid}/input.csv",
        format="csv",
    )
    assert restarted.delete(uri, headers=owner).status_code == 204
    assert any(
        item["id"] == "csv" and item["name"] == "Environment CSV"
        for item in restarted.get(root, headers=owner).get_json()["items"]
    )
    assert (tmp_path / "files" / wid / "input.csv").is_file()
