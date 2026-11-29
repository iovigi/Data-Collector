"""Collection source selection preserves legacy Mongo storage and enforces tenant access."""

from __future__ import annotations

from typing import Any

import fakeredis
import mongomock
from data_collector.app import create_app
from data_collector.bff.allowlist import is_allowed_backend_path
from data_collector.config import Settings
from data_collector.domain.data_sources import LocalFileSource
from data_collector.infrastructure.source_adapters import SourcePage
from flask import Flask
from flask.testing import FlaskClient


def _workspace(
    app: Flask, client: FlaskClient, email: str, slug: str
) -> tuple[dict[str, str], dict[str, Any], dict[str, Any]]:
    password = "DisposableSourceTest123!"
    app.extensions["container"].auth_service.register_user(email, password)
    login = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.get_json()['access_token']}"}
    workspace = client.post(
        "/api/v1/workspaces", json={"slug": slug, "name": slug}, headers=headers
    ).get_json()
    project = client.post(
        f"/api/v1/workspaces/{workspace['id']}/projects",
        json={"slug": slug, "name": slug},
        headers=headers,
    ).get_json()
    return headers, workspace, project


def test_collection_switching_preserves_source_documents_and_permissions(tmp_path) -> None:
    settings = Settings(
        app_env="test",
        jwt_secret_key="test-jwt-secret-key-at-least-32-chars!!",
        collection_source_file_root=str(tmp_path),
    )
    app = create_app(
        settings,
        mongo_client=mongomock.MongoClient(),
        redis_client=fakeredis.FakeRedis(),
        ensure_indexes=True,
    )
    client = app.test_client()
    owner, workspace, project = _workspace(app, client, "source@example.test", "source")
    outsider, other_workspace, _ = _workspace(app, client, "other@example.test", "other")
    container = app.extensions["container"]
    viewer = container.auth_service.register_user("viewer@example.test", "DisposableSourceTest123!")
    container.workspaces.set_membership(workspace["id"], viewer["id"], "viewer")
    login = client.post(
        "/api/v1/auth/login",
        json={"email": "viewer@example.test", "password": "DisposableSourceTest123!"},
    )
    viewer_headers = {"Authorization": f"Bearer {login.get_json()['access_token']}"}
    collection = client.post(
        f"/api/v1/projects/{project['id']}/collections",
        headers=owner,
        json={"slug": "legacy", "schema_json": {}},
    ).get_json()
    cid = collection["id"]
    root = f"/api/v1/collections/{cid}"
    saved = client.post(root + "/records", headers=owner, json={"data": {"text": "legacy"}})
    assert saved.status_code == 201
    db = container.mongo.db
    before = [list(db[name].find()) for name in ("collections", "records")]
    assert db.collection_source_bindings.count_documents({}) == 0

    data_file = tmp_path / "data.csv"
    data_file.write_text("name\nA\nB\n", encoding="utf-8")
    settings.collection_sources.update(
        {
            "csv": LocalFileSource(
                workspace_id=workspace["id"],
                name="CSV feed",
                kind="local_file",
                path="data.csv",
                format="csv",
            ),
            "outside": LocalFileSource(
                workspace_id=other_workspace["id"],
                name="Other feed",
                kind="local_file",
                path="data.csv",
                format="csv",
            ),
            "escape": LocalFileSource(
                workspace_id=workspace["id"],
                name="Invalid",
                kind="local_file",
                path=str(data_file),
                format="csv",
            ),
        }
    )

    result = client.get(root + "/source", headers=owner).get_json()
    assert result["kind"] == "builtin_mongodb" and result["id"] is None
    assert db.collection_source_bindings.count_documents({}) == 0
    assert is_allowed_backend_path(f"collections/{cid}/source/rows")
    assert client.get(root + "/source", headers=outsider).status_code in (403, 404)
    assert client.get(root + "/sources", headers=viewer_headers).status_code == 403
    assert (
        client.put(root + "/source", headers=viewer_headers, json={"source_id": "csv"}).status_code
        == 403
    )
    assert (
        client.put(root + "/source", headers=owner, json={"source_id": "outside"}).status_code
        == 404
    )
    choices = client.get(root + "/sources", headers=owner).get_json()["items"]
    assert {source["id"] for source in choices} == {None, "csv", "escape"}
    assert all(set(source) == {"id", "name", "kind"} for source in choices)

    path = root + "/source/rows"
    assert client.put(root + "/source", headers=owner, json={"source_id": "csv"}).status_code == 200
    first = client.get(path, headers=viewer_headers, query_string={"source_id": "csv", "limit": 1})
    assert first.status_code == 200
    assert first.get_json()["items"] == [{"name": "A"}]
    cursor = first.get_json()["next_cursor"]
    second = client.get(
        path, headers=owner, query_string={"source_id": "csv", "limit": 1, "cursor": cursor}
    ).get_json()
    assert second["items"] == [{"name": "B"}]
    assert second["next_cursor"] is None
    assert client.get(root + "/records", headers=owner).get_json()["items"][0]["data"] == {
        "text": "legacy"
    }

    data_file.write_text("name\nC\nD\n", encoding="utf-8")
    assert (
        client.get(
            path, headers=owner, query_string={"source_id": "csv", "cursor": cursor}
        ).status_code
        == 409
    )
    assert (
        client.put(root + "/source", headers=owner, json={"source_id": "escape"}).status_code == 200
    )
    assert client.get(path, headers=owner, query_string={"source_id": "escape"}).status_code == 422
    assert client.get(path, headers=owner, query_string={"source_id": "csv"}).status_code == 409
    assert client.put(root + "/source", headers=owner, json={"source_id": None}).status_code == 200
    assert client.get(root + "/source", headers=owner).get_json()["kind"] == "builtin_mongodb"
    assert db.collection_source_bindings.count_documents({}) == 0
    assert before == [list(db[name].find()) for name in ("collections", "records")]


def test_custom_connector_through_application_wiring() -> None:
    class DemoAdapter:
        def read_page(self, *, position: Any, limit: int) -> SourcePage:
            return SourcePage([{"position": position, "limit": limit}])

    settings = Settings(app_env="test", jwt_secret_key="test-jwt-secret-key-at-least-32-chars!!")
    app = create_app(
        settings,
        mongo_client=mongomock.MongoClient(),
        redis_client=fakeredis.FakeRedis(),
        source_adapters={"demo": DemoAdapter()},
    )
    client = app.test_client()
    owner, workspace, project = _workspace(app, client, "custom@example.test", "custom")
    from data_collector.domain.data_sources import CustomSource

    settings.collection_sources["demo"] = CustomSource(
        kind="custom", workspace_id=workspace["id"], name="Demo adapter"
    )
    collection = client.post(
        f"/api/v1/projects/{project['id']}/collections",
        headers=owner,
        json={"slug": "custom", "schema_json": {}},
    ).get_json()
    root = f"/api/v1/collections/{collection['id']}/source"
    assert client.put(root, headers=owner, json={"source_id": "demo"}).status_code == 200
    response = client.get(
        root + "/rows", headers=owner, query_string={"source_id": "demo", "limit": 5}
    )
    assert response.status_code == 200
    assert response.get_json()["items"] == [{"position": None, "limit": 5}]
