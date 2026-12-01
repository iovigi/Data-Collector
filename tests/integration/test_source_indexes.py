"""Index lifecycle and workspace access via the source API."""

from pathlib import Path

import fakeredis
import mongomock
import pytest
from data_collector.app import create_app
from data_collector.config import Settings
from data_collector.domain.data_sources import MongoDBSource


def test_source_index_rest_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(
        app_env="test",
        source_config_db=str(tmp_path / "sources.sqlite"),
    )
    remote = mongomock.MongoClient()
    collection = remote.external_catalog.events
    collection.insert_many([{"code": 1, "label": "same"}, {"code": 2, "label": "same"}])
    monkeypatch.setenv("TEST_INDEX_MONGO", "mongodb://remote.test/")
    monkeypatch.setattr(
        "data_collector.infrastructure.source_indexes.MongoClient", lambda *args, **kwargs: remote
    )
    app = create_app(
        settings, mongo_client=mongomock.MongoClient(), redis_client=fakeredis.FakeRedis()
    )
    container = app.extensions["container"]
    client = app.test_client()

    def register(email: str):
        user = container.auth_service.register_user(email, "DisposableIndexPassword!")
        response = client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": "DisposableIndexPassword!"},
        )
        return user["id"], {"Authorization": f"Bearer {response.get_json()['access_token']}"}

    _, owner = register("owner.indexes@example.test")
    viewer_id, viewer = register("viewer.indexes@example.test")
    _, outsider = register("outsider.indexes@example.test")
    workspace = client.post(
        "/api/v1/workspaces", headers=owner, json={"slug": "source-indexes", "name": "Indexes"}
    ).get_json()["id"]
    container.workspaces.set_membership(workspace, viewer_id, "viewer")
    source = MongoDBSource(
        kind="mongodb",
        workspace_id=workspace,
        name="External",
        uri_env="TEST_INDEX_MONGO",
        write_uri_env="TEST_INDEX_MONGO",
        database="external_catalog",
        collection="events",
        allow_schema_changes=True,
    )
    settings.collection_sources["events"] = source
    settings.collection_sources["read-only"] = source.model_copy(
        update={"allow_schema_changes": False}
    )
    settings.collection_sources["managed"] = source.model_copy(
        update={"database": settings.mongodb_db}
    )

    base = f"/api/v1/workspaces/{workspace}/sources"
    route = f"{base}/events/indexes"
    enabled = {
        "operation": "create",
        "definition": {"name": "idx_code", "method": "btree", "keys": [{"field": "code"}]},
    }
    assert client.get(route, headers=outsider).status_code == 404
    assert client.get(route, headers=viewer).get_json()["items"][0]["manageable"] is False
    assert client.post(route, headers=viewer, json=enabled).status_code == 403
    assert client.post(f"{base}/read-only/indexes", headers=owner, json=enabled).status_code == 403
    assert client.post(f"{base}/managed/indexes", headers=owner, json=enabled).status_code == 403
    preview = client.post(route, headers=owner, json=enabled)
    assert preview.status_code == 200 and not preview.get_json()["applied"]
    assert collection.index_information().keys() == {"_id_"}
    assert client.post(route, headers=owner, json={**enabled, "apply": True}).status_code == 200
    assert collection.index_information().keys() == {"_id_", "idx_code"}

    replacement = {
        "operation": "replace",
        "existing_name": "idx_code",
        "definition": {
            "name": "idx_label",
            "method": "btree",
            "keys": [{"field": "label", "order": "desc"}],
            "unique": True,
        },
        "apply": True,
    }
    assert client.post(route, headers=owner, json=replacement).status_code == 503
    assert collection.index_information().keys() == {"_id_", "idx_code"}
    replacement["definition"]["unique"] = False
    assert client.post(route, headers=owner, json=replacement).status_code == 200
    assert collection.index_information().keys() == {"_id_", "idx_label"}

    drop = {"operation": "drop", "existing_name": "_id_", "apply": True}
    assert client.post(route, headers=owner, json=drop).status_code == 422
    assert (
        client.post(route, headers=owner, json={**drop, "existing_name": "idx_label"}).status_code
        == 200
    )
    assert collection.index_information().keys() == {"_id_"}
    assert collection.count_documents({}) == 2

    schema = client.get("/api/v1/openapi.json").get_json()
    assert "IndexChange" in schema["components"]["schemas"]
