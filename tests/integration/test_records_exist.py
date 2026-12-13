"""POST /collections/{cid}/records/exists: which producer keys are stored."""

from __future__ import annotations

import fakeredis
import mongomock
import pytest
from data_collector.app import create_app
from data_collector.config import Settings


@pytest.fixture
def api_ctx():
    settings = Settings(
        app_env="test",
        jwt_secret_key="integration-test-jwt-secret-key-32-bytes!",
        allowed_origins=["http://localhost:3000"],
    )
    app = create_app(
        settings,
        mongo_client=mongomock.MongoClient(),
        redis_client=fakeredis.FakeRedis(),
        ensure_indexes=True,
    )
    app.config["TESTING"] = True
    container = app.extensions["container"]
    with app.test_client() as client:
        yield client, container
    container.close()


def _user(client, container, email: str) -> dict[str, str]:
    container.auth_service.register_user(email, "StrongPassword123!")
    tokens = client.post(
        "/api/v1/auth/login", json={"email": email, "password": "StrongPassword123!"}
    ).get_json()
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def _collection(client, headers, slug: str) -> str:
    wid = client.post(
        "/api/v1/workspaces", json={"slug": f"{slug}-ws", "name": slug}, headers=headers
    ).get_json()["id"]
    pid = client.post(
        f"/api/v1/workspaces/{wid}/projects", json={"slug": "crm", "name": "CRM"}, headers=headers
    ).get_json()["id"]
    return client.post(
        f"/api/v1/projects/{pid}/collections",
        json={"slug": "leads", "schema_json": {"type": "object"}, "searchable_fields": ["name"]},
        headers=headers,
    ).get_json()["id"]


def _lead(key: str) -> dict:
    return {"name": key, "dc_event": {"source_key": key, "entity_type": "business"}}


def test_exists_names_the_stored_keys_only(api_ctx):
    client, container = api_ctx
    alice = _user(client, container, "alice@example.com")
    cid = _collection(client, alice, "alice")
    other = _collection(client, alice, "other")
    created = client.post(
        f"/api/v1/collections/{cid}/records/batch",
        json={"items": [_lead("business:a"), _lead("business:b"), {"name": "no key"}]},
        headers=alice,
    )
    assert created.status_code in (200, 201, 207)
    client.post(f"/api/v1/collections/{other}/records/batch", json={"items": [_lead("business:c")]},
                headers=alice)
    rid = client.get(f"/api/v1/collections/{cid}/records", headers=alice).get_json()["items"]
    deleted = next(r for r in rid if r["data"]["name"] == "business:b")
    assert client.delete(
        f"/api/v1/collections/{cid}/records/{deleted['id']}",
        json={"expected_version": deleted["version"]},
        headers=alice,
    ).status_code in (200, 204)

    resp = client.post(
        f"/api/v1/collections/{cid}/records/exists",
        json={"values": ["business:c", "business:a", "business:b", "business:a", "business:x"]},
        headers=alice,
    )
    assert resp.status_code == 200
    assert resp.get_json() == {"key": "dc_event.source_key", "existing": ["business:a"]}


def test_exists_is_bounded_scoped_and_private(api_ctx):
    client, container = api_ctx
    alice = _user(client, container, "alice2@example.com")
    bob = _user(client, container, "bob@example.com")
    cid = _collection(client, alice, "alice2")
    url = f"/api/v1/collections/{cid}/records/exists"
    assert client.post(url, json={"values": ["k"]}, headers=bob).status_code == 404
    assert client.post(url, json={"values": []}, headers=alice).status_code == 422
    assert client.post(url, json={"values": ["k"] * 501}, headers=alice).status_code == 422
    assert client.post(url, json={"key": "name", "values": ["k"]}, headers=alice).status_code == 422


def test_the_source_key_index_exists(api_ctx):
    _, container = api_ctx
    names = container.mongo._db.records.index_information()  # noqa: SLF001
    assert "records_dc_source_key" in names
