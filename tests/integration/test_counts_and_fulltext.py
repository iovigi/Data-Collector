"""Integration tests for tiered counts, query planner, isolated fulltext, and MCP tools."""

from __future__ import annotations

import fakeredis
import mongomock
from data_collector.app import create_app
from data_collector.config import Settings
from data_collector.mcp.tools import list_tool_names
from pymongo.errors import ExecutionTimeout


def _register_and_login(app, client, email: str) -> str:
    app.extensions["container"].auth_service.register_user(email, "VeryStrongPassword123!")
    login = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "VeryStrongPassword123!"},
    )
    assert login.status_code == 200
    return str(login.get_json()["access_token"])


def test_tiered_counts_batch_isolation_and_no_source_writes(monkeypatch) -> None:
    cfg = Settings(
        app_env="test",
        jwt_secret_key="test-jwt-secret-key-at-least-32-chars!!",
        fulltext_search_enabled=False,
    )
    app = create_app(
        cfg,
        mongo_client=mongomock.MongoClient(),
        redis_client=fakeredis.FakeRedis(),
        ensure_indexes=True,
    )
    client = app.test_client()
    tok_a = _register_and_login(app, client, "alice@example.com")
    tok_b = _register_and_login(app, client, "bob@example.com")
    h_a = {"Authorization": f"Bearer {tok_a}"}
    h_b = {"Authorization": f"Bearer {tok_b}"}

    ws = client.post(
        "/api/v1/workspaces", json={"slug": "ws-cnt", "name": "Count WS"}, headers=h_a
    ).get_json()
    proj = client.post(
        f"/api/v1/workspaces/{ws['id']}/projects",
        json={"slug": "proj-cnt", "name": "Project Count"},
        headers=h_a,
    ).get_json()
    assert "id" in proj, proj
    col = client.post(
        f"/api/v1/projects/{proj['id']}/collections",
        json={"slug": "events", "schema_json": {}, "searchable_fields": ["msg"]},
        headers=h_a,
    ).get_json()
    assert "id" in col, col

    # Batch on cold cache returns 'pending' with value=None (never 0) and omits unauthorized.
    batch_cold = client.post(
        "/api/v1/collections/counts",
        json={"collection_ids": [col["id"]]},
        headers=h_a,
    )
    assert batch_cold.status_code == 200
    item = batch_cold.get_json()["items"][0]
    assert item["active"]["accuracy"] == "pending"
    assert item["active"]["value"] is None

    # Tenant B cannot see Tenant A's collection count in batch.
    batch_b = client.post(
        "/api/v1/collections/counts",
        json={"collection_ids": [col["id"]]},
        headers=h_b,
    )
    assert batch_b.status_code == 200
    assert batch_b.get_json()["items"] == []

    # Create 2 records, then query single count (computes bounded exact -> caches it).
    for i in range(2):
        r = client.post(
            f"/api/v1/collections/{col['id']}/records",
            json={"data": {"msg": f"hello {i}"}},
            headers=h_a,
        )
        assert r.status_code == 201

    c1 = client.get(f"/api/v1/collections/{col['id']}/record-count", headers=h_a)
    assert c1.status_code == 200
    assert c1.get_json()["active"]["value"] == 2
    assert c1.get_json()["active"]["accuracy"] == "exact_as_of"

    # Subsequent batch hit comes from cache.
    batch_warm = client.post(
        "/api/v1/collections/counts",
        json={"collection_ids": [col["id"]]},
        headers=h_a,
    )
    assert batch_warm.status_code == 200
    assert batch_warm.get_json()["items"][0]["active"]["value"] == 2
    assert batch_warm.get_json()["items"][0]["active"]["source"] == "cache"

    # Refresh returns 202 Accepted.
    ref = client.post(f"/api/v1/collections/{col['id']}/record-count/refresh", headers=h_a)
    assert ref.status_code == 202

    container = app.extensions["container"]
    service = container.collection_counts
    records = container.mongo.db.records
    # A slow count exceeds the cold-read budget but can complete on explicit refresh.
    count_documents = type(records).count_documents
    budgets = []

    def slow_count(collection, query, *, hint, maxTimeMS):
        assert list(collection.index_information()[hint]["key"])[:4] == [
            ("workspace_id", 1), ("project_id", 1), ("collection_id", 1), ("deleted_at", 1),
        ]
        budgets.append(maxTimeMS)
        if maxTimeMS < 1500:
            raise ExecutionTimeout("Exceeded time limit", 50)
        return count_documents(collection, query, hint=hint, maxTimeMS=maxTimeMS)

    service.invalidate_collection(ws["id"], proj["id"], col["id"])
    monkeypatch.setattr(type(records), "count_documents", slow_count)
    count_path = f"/api/v1/collections/{col['id']}/record-count"
    assert client.get(count_path, headers=h_a).get_json()["status"] == "unavailable"
    refreshed = client.post(f"{count_path}/refresh", headers=h_a)
    assert refreshed.status_code == 202
    assert refreshed.get_json()["active"]["value"] == 2
    assert budgets == [1000, 15000]

    monkeypatch.setattr(cfg, "collection_count_refresh_max_time_ms", 1000)
    timed_out = client.post(f"{count_path}/refresh", headers=h_a)
    assert timed_out.status_code == 503
    assert timed_out.get_json()["error"]["message"] == "Source count exceeded 1000ms budget"
    assert client.get(count_path, headers=h_a).get_json()["active"]["value"] == 2

    # Broad contains is blocked with 422 QUERY_NOT_INDEXED.
    bad_search = client.post(
        f"/api/v1/collections/{col['id']}/records/search",
        json={"filter": {"field": "msg", "op": "contains", "value": "hello"}},
        headers=h_a,
    )
    assert bad_search.status_code == 422
    assert bad_search.get_json()["error"]["code"] == "QUERY_NOT_INDEXED"

    # Fulltext disabled returns 503 SEARCH_INDEX_NOT_READY.
    ft_off = client.post(
        f"/api/v1/collections/{col['id']}/records/fulltext",
        json={"query": "hello"},
        headers=h_a,
    )
    assert ft_off.status_code == 503
    assert ft_off.get_json()["error"]["code"] == "SEARCH_INDEX_NOT_READY"


def test_fulltext_backfill_hydration_and_soft_delete_suppression() -> None:
    cfg = Settings(
        app_env="test",
        jwt_secret_key="test-jwt-secret-key-at-least-32-chars!!",
        fulltext_search_enabled=True,
        fulltext_search_backend="memory",
        search_backfill_enabled=True,
    )
    app = create_app(
        cfg,
        mongo_client=mongomock.MongoClient(),
        redis_client=fakeredis.FakeRedis(),
        ensure_indexes=True,
    )
    client = app.test_client()
    container = app.extensions["container"]

    tok_a = _register_and_login(app, client, "owner_ft@example.com")
    tok_b = _register_and_login(app, client, "other_ft@example.com")
    h_a = {"Authorization": f"Bearer {tok_a}"}
    h_b = {"Authorization": f"Bearer {tok_b}"}

    ws = client.post(
        "/api/v1/workspaces", json={"slug": "ws-ft", "name": "FT WS"}, headers=h_a
    ).get_json()
    proj = client.post(
        f"/api/v1/workspaces/{ws['id']}/projects",
        json={"slug": "proj-ft", "name": "Project FT"},
        headers=h_a,
    ).get_json()
    assert "id" in proj, proj
    col = client.post(
        f"/api/v1/projects/{proj['id']}/collections",
        json={"slug": "logs", "schema_json": {}, "searchable_fields": ["details"]},
        headers=h_a,
    ).get_json()
    assert "id" in col, col

    status_url = f"/api/v1/collections/{col['id']}/search/status"
    search_url = f"/api/v1/collections/{col['id']}/records/fulltext"
    cold = client.get(status_url, headers=h_a).get_json()
    assert cold["state"] == "not_indexed"
    assert cold["ready"] is False
    assert client.post(search_url, json={"query": "Payment"}, headers=h_a).status_code == 503

    r1 = client.post(
        f"/api/v1/collections/{col['id']}/records",
        json={"data": {"details": {"message": "Payment failed at gateway"}}},
        headers=h_a,
    ).get_json()
    r2 = client.post(
        f"/api/v1/collections/{col['id']}/records",
        json={"data": {"details": {"message": "Payment succeeded"}}},
        headers=h_a,
    ).get_json()

    # Plan dry-run + backfill into memory search backend
    plan = container.search_indexer.plan_backfill(col["id"])
    assert plan["safe_to_index"] is True
    cp = container.search_indexer.backfill_collection(col["id"], batch_size=1)
    assert cp["processed_count"] == 2
    assert cp["coverage"] == "complete"

    # Search status reports ready & complete
    st = client.get(f"/api/v1/collections/{col['id']}/search/status", headers=h_a)
    assert st.status_code == 200
    assert st.get_json()["indexed_records"] == 2

    # Fulltext hit returns hydrated record + highlights
    ft = client.post(
        f"/api/v1/collections/{col['id']}/records/fulltext",
        json={"query": '"Payment failed"'},
        headers=h_a,
    )
    assert ft.status_code == 200
    items = ft.get_json()["items"]
    assert len(items) == 1
    assert items[0]["record"]["id"] == r1["id"]

    first = client.post(search_url, json={"query": "Payment", "limit": 1}, headers=h_a).get_json()
    assert first["has_more"] is True
    next_cursor = first["next_cursor"]
    second = client.post(
        search_url, json={"query": "Payment", "limit": 1, "cursor": next_cursor}, headers=h_a
    ).get_json()
    assert second["has_more"] is False
    assert first["items"][0]["record"]["id"] != second["items"][0]["record"]["id"]
    for body in (
        {"query": "other term", "limit": 1, "cursor": next_cursor},
        {"query": "Payment", "limit": 1, "cursor": "1"},
        {"query": "Payment", "filters": {"field": "details.message", "op": "eq", "value": "x"}},
    ):
        assert client.post(search_url, json=body, headers=h_a).status_code == 422

    # Tenant B cannot access Tenant A's collection (404/403).
    ft_b = client.post(
        f"/api/v1/collections/{col['id']}/records/fulltext",
        json={"query": "Payment"},
        headers=h_b,
    )
    assert ft_b.status_code in (403, 404)

    # Soft-delete r1 in source MongoDB -> hydration suppresses stale hit!
    del_res = client.delete(
        f"/api/v1/collections/{col['id']}/records/{r1['id']}",
        json={"expected_version": r1["version"]},
        headers=h_a,
    )
    assert del_res.status_code == 200

    ft_after_del = client.post(
        f"/api/v1/collections/{col['id']}/records/fulltext",
        json={"query": "Payment"},
        headers=h_a,
    )
    assert ft_after_del.status_code == 200
    returned_ids = [it["record"]["id"] for it in ft_after_del.get_json()["items"]]
    assert r1["id"] not in returned_ids
    assert r2["id"] in returned_ids

    edit = client.patch(
        f"/api/v1/collections/{col['id']}/records/{r2['id']}",
        json={"patch": {"details": {"message": "New text"}}, "expected_version": r2["version"]},
        headers=h_a,
    )
    assert edit.status_code == 200
    stale_search = client.post(search_url, json={"query": "Payment"}, headers=h_a)
    assert stale_search.get_json()["items"] == []
    container.search_indexer.backfill_collection(col["id"], reset=True)
    current_search = client.post(search_url, json={"query": "New text"}, headers=h_a)
    assert current_search.get_json()["items"][0]["record"]["version"] == edit.get_json()["version"]

    # New read-only MCP tools are registered
    tools = list_tool_names()
    assert "dc_get_collection_count" in tools
    assert "dc_fulltext_search" in tools


def test_text_search_reads_nested_values_in_creation_order_without_fulltext(monkeypatch) -> None:
    from datetime import UTC, datetime

    from bson import ObjectId
    from data_collector.services import record_service

    monkeypatch.setattr(record_service, "_TEXT_SCAN_BATCH_SIZE", 2)
    settings = Settings(
        app_env="test",
        jwt_secret_key="test-jwt-secret-key-at-least-32-chars!!",
        fulltext_search_enabled=False,
    )
    app = create_app(
        settings,
        mongo_client=mongomock.MongoClient(),
        redis_client=fakeredis.FakeRedis(),
        ensure_indexes=True,
    )
    client = app.test_client()
    token = _register_and_login(app, client, "text-search@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    def post(path: str, body: dict, status: int = 200) -> dict:
        response = client.post(f"/api/v1/{path}", json=body, headers=headers)
        assert response.status_code == status, response.get_json()
        return response.get_json()

    workspace = post("workspaces", {"slug": "text", "name": "Text"}, 201)
    project = post(f"workspaces/{workspace['id']}/projects", {"slug": "text", "name": "Text"}, 201)
    collection = post(
        f"projects/{project['id']}/collections", {"slug": "text", "schema_json": {}}, 201
    )
    other = post(f"projects/{project['id']}/collections", {"slug": "other", "schema_json": {}}, 201)
    source = app.extensions["container"].mongo.db.records

    def record(day: int, data: dict, cid: str = collection["id"], deleted: bool = False) -> str:
        date = datetime(2026, 11, day, tzinfo=UTC)
        oid = ObjectId()
        source.insert_one(
            {
                "_id": oid,
                "workspace_id": workspace["id"],
                "project_id": project["id"],
                "collection_id": cid,
                "created_at": date,
                "deleted_at": date if deleted else None,
                "data": data,
            }
        )
        return str(oid)

    oldest = record(1, {"message": "СОФИЯ (dns)"})
    newer = record(2, {"values": [{"text": "София (DNS) connection"}]})
    same_date = record(2, {"text": "Event: София (DNS)"})
    record(3, {"София (DNS)": "only a field name"})
    record(4, {"text": "Unrelated"})
    record(5, {"text": "София (DNS)"}, deleted=True)
    record(6, {"text": "София (DNS)"}, cid=other["id"])

    endpoint = f"collections/{collection['id']}/records/search"
    query = {"text": "  софия (dns)  ", "limit": 1}
    first = post(endpoint, query)
    assert first["items"] == []
    assert first["scanned"] == 2
    assert first["has_more"] is True
    cursor = first["next_cursor"]
    post(endpoint, {**query, "text": "different", "cursor": cursor}, 422)
    post(
        endpoint,
        {**query, "sort": [{"field": "created_at", "direction": "asc"}], "cursor": cursor},
        422,
    )
    post(f"collections/{other['id']}/records/search", {**query, "cursor": cursor}, 422)

    for expected in (same_date, newer, oldest):
        page = post(endpoint, {**query, "cursor": cursor})
        assert [row["id"] for row in page["items"]] == [expected]
        cursor = page["next_cursor"]
    assert cursor is None

    asc = post(endpoint, {**query, "sort": [{"field": "created_at", "direction": "asc"}]})
    assert [row["id"] for row in asc["items"]] == [oldest]
    assert asc["has_more"] is True

    outsider = _register_and_login(app, client, "text-outsider@example.com")
    unauthorized = client.post(
        f"/api/v1/{endpoint}", json=query, headers={"Authorization": f"Bearer {outsider}"}
    )
    assert unauthorized.status_code in (403, 404)
