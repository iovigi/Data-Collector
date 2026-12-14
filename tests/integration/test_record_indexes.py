"""Physical index lifecycle and query plans on a dedicated, disposable MongoDB database."""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import fakeredis
import mongomock
import pytest
from data_collector.app import create_app
from data_collector.config import Settings
from data_collector.domain.identities import Actor, PrincipalType, Role, Scope
from data_collector.infrastructure.oauth import MCP_OAUTH_SCOPES, WRITE_OAUTH_SCOPES
from data_collector.mcp.auth import reset_mcp_actor, set_mcp_actor
from data_collector.mcp.tools import build_mcp_server
from pymongo import MongoClient

URI = os.environ.get("DC_TEST_MONGODB_URI")
PASSWORD = "StrongPassword123!"
CREATE = {
    "name": "contacts",
    "keys": [
        {"field": "business_key", "direction": "asc"},
        {"field": "created_at", "direction": "desc"},
        {"field": "id", "direction": "desc"},
    ],
}
FILTER = {
    "eq": {"field": "business_key", "op": "EQ", "value": "key-0"},
    "in": {"field": "business_key", "op": "IN", "value": ["key-0", "key-1", "key-2"]},
}


@pytest.fixture(params=["mock", pytest.param("mongo", marks=pytest.mark.skipif(
    not URI, reason="Set DC_TEST_MONGODB_URI to run physical index tests"
))])
def env(request):
    name = f"dc_index_test_{uuid4().hex}"
    mongo = (
        MongoClient(URI, tz_aware=True, serverSelectionTimeoutMS=3000)
        if request.param == "mongo" else mongomock.MongoClient(tz_aware=True)
    )
    settings = Settings(
        app_env="test", mongodb_db=name, mcp_allow_writes=True,
        jwt_secret_key="test-signing-key-record-indexes-32-bytes",
        index_explain_max_time_ms=3000, structured_search_max_time_ms=3000,
    )
    app = create_app(
        settings, mongo_client=mongo, redis_client=fakeredis.FakeRedis(), ensure_indexes=True
    )
    ctr = app.extensions["container"]
    owner = ctr.auth_service.register_user("owner@example.com", PASSWORD)
    other = ctr.auth_service.register_user("other@example.com", PASSWORD)
    user = Actor(owner["id"], PrincipalType.USER)
    outsider = Actor(other["id"], PrincipalType.USER)
    service = ctr.collection_service
    ws = service.create_workspace(user, slug="test", name="Test")
    project = service.create_project(user, ws["id"], slug="leads", name="Leads")
    col = service.create_collection(
        user, project["id"], slug="leads-contact-v2", schema_json={},
        searchable_fields=["business_key", "company.region"],
        sortable_fields=["company.rank"],
    )
    sibling = service.create_collection(
        user, project["id"], slug="other-contacts", schema_json={},
        searchable_fields=["business_key"],
    )
    with app.test_client() as client:
        def headers(email):
            session = client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
            return {"Authorization": f"Bearer {session.json['access_token']}"}

        yield (
            client, ctr, user, outsider, col, sibling, headers("owner@example.com"),
            headers("other@example.com"), request.param,
        )
    mongo.drop_database(name)
    ctr.close()


def test_index_rest_permissions_and_dry_run(env):
    client, ctr, user, outsider, col, sibling, owner, other, _ = env
    cid = col["id"]
    path = f"/api/v1/collections/{cid}/indexes"
    initial = client.get(path, headers=owner)
    assert initial.status_code == 200
    assert initial.json["physical_collection"] == "records"
    assert all(not index["can_drop"] for index in initial.json["items"])
    assert client.get(path, headers=other).status_code == 404

    ctr.workspaces.set_membership(col["workspace_id"], outsider.principal_id, Role.VIEWER.value)
    assert client.get(path, headers=other).status_code == 403
    assert client.post(path, headers=other, json=CREATE).status_code == 403

    preview = client.post(path, headers=owner, json=CREATE)
    assert preview.status_code == 200, preview.json
    assert preview.json["applied"] is False
    assert preview.json["partial_filter"] == {
        "workspace_id": col["workspace_id"], "project_id": col["project_id"],
        "collection_id": cid, "deleted_at": None,
    }
    assert preview.json["keys"] == [
        {"field": "data.business_key", "direction": 1},
        {"field": "created_at", "direction": -1},
        {"field": "_id", "direction": -1},
    ]
    assert client.get(path, headers=owner).json == initial.json

    confirm = {**CREATE, "dry_run": False, "confirmation_token": preview.json["confirmation_token"]}
    wrong_collection = client.post(
        f"/api/v1/collections/{sibling['id']}/indexes", headers=owner, json=confirm,
    )
    assert wrong_collection.status_code == 403
    assert client.post(
        path, headers=owner, json={**confirm, "name": "different"}
    ).status_code == 403
    assert client.post(
        path, headers=owner, json={**CREATE, "dry_run": False}
    ).status_code == 403
    assert client.post(path + "/drop", headers=owner, json={"name": "_id_"}).status_code == 403
    assert client.post(
        path, headers=owner, json={**CREATE, "keys": [{"field": "$where", "direction": "asc"}]},
    ).status_code == 422
    assert client.post(
        path, headers=owner, json={**CREATE, "keys": [CREATE["keys"][0]] * 2},
    ).status_code == 422

    restricted = replace(
        user, scopes=frozenset({Scope.INDEXES_READ}),
        allowed_collection_ids=frozenset({sibling["id"]}),
    )
    from data_collector.domain.exceptions import AuthorizationError

    with pytest.raises(AuthorizationError):
        ctr.record_indexes.list_indexes(restricted, cid)


async def test_mcp_scopes_and_dry_run(env):
    _, ctr, user, _, col, _, _, _, kind = env
    cid = col["id"]
    mcp = build_mcp_server(ctr)
    names = {tool.name for tool in await mcp.list_tools()}
    assert {
        "dc_list_indexes", "dc_create_index", "dc_drop_index", "dc_explain_query",
        "dc_index_stats", "dc_recommend_indexes", "dc_search_records",
    } <= names
    assert {"indexes:read", "indexes:manage"} <= set(MCP_OAUTH_SCOPES)
    assert "indexes:read" not in WRITE_OAUTH_SCOPES and "indexes:manage" in WRITE_OAUTH_SCOPES

    async def call(actor, tool, **args):
        token = set_mcp_actor(actor)
        try:
            _, result = await mcp.call_tool(tool, {"collection_id": cid, **args})
            return result
        finally:
            reset_mcp_actor(token)

    reader = replace(
        user, is_mcp=True, credential="oauth", client_id="mcp-test",
        scopes=frozenset({Scope.INDEXES_READ, Scope.INDEXES_MANAGE}),
    )
    writer = replace(reader, mcp_allow_writes=True)
    legacy = replace(reader, scopes=frozenset({Scope.RECORDS_READ}))
    assert (await call(legacy, "dc_list_indexes"))["error"]["code"] == "FORBIDDEN"
    assert (await call(reader, "dc_list_indexes"))["ok"]
    assert (await call(reader, "dc_create_index", **CREATE))["error"]["code"] == "FORBIDDEN"
    preview = await call(writer, "dc_create_index", **CREATE)
    assert preview["ok"] and not preview["applied"]
    wrong_client = replace(writer, client_id="another-client")
    apply = {**CREATE, "dry_run": False, "confirmation_token": preview["confirmation_token"]}
    assert (await call(wrong_client, "dc_create_index", **apply))["error"]["code"] == "FORBIDDEN"
    if kind == "mongo":
        assert (await call(writer, "dc_create_index", **apply))["applied"]
        assert (await call(reader, "dc_index_stats"))["ok"]
        assert (await call(reader, "dc_explain_query", execution_stats=True))["ok"]
        assert (await call(reader, "dc_recommend_indexes", filter=FILTER["eq"]))["ok"]
        drop = await call(writer, "dc_drop_index", name=preview["name"])
        assert drop["ok"] and not drop["applied"]
        assert (await call(
            writer, "dc_drop_index", name=preview["name"], dry_run=False,
            confirm_name=preview["name"], confirmation_token=drop["confirmation_token"],
        ))["applied"]


def test_projection_keeps_cursor_without_exposing_sort_field(env):
    client, ctr, user, _, col, _, owner, _, _ = env
    for rank in [1, 2, 2, 4, 5]:
        ctr.record_service.create_record(user, col["id"], {
            "business_key": f"b-{rank}", "company": {"rank": rank, "region": "Sofia"},
        })
    path = f"/api/v1/collections/{col['id']}/records/search"
    query = {
        "fields": ["business_key", "company.region"],
        "sort": [{"field": "company.rank", "direction": "asc"}],
        "limit": 1,
    }
    rows = []
    for _ in range(5):
        page = client.post(path, headers=owner, json=query)
        assert page.status_code == 200, page.json
        item = page.json["items"][0]
        rows.append(item["data"]["business_key"])
        assert item["data"]["company"] == {"region": "Sofia"}
        assert "_dc_cursor_value" not in item
        query["cursor"] = page.json["next_cursor"]
    assert rows == ["b-1", "b-2", "b-2", "b-4", "b-5"]
    assert query["cursor"] is None


def test_mongodb_business_key_plans_and_lifecycle(env):
    client, ctr, _, _, col, sibling, owner, _, kind = env
    if kind != "mongo":
        pytest.skip("This test measures real MongoDB query plans")
    db = ctr.mongo.db
    start = datetime(2026, 12, 1, tzinfo=UTC)
    for offset in range(0, 40_000, 2_000):
        db.records.insert_many([
            {
                "workspace_id": col["workspace_id"], "project_id": col["project_id"],
                "collection_id": col["id"], "deleted_at": None,
                "created_at": start + timedelta(seconds=i // 2),
                "data": {"business_key": f"key-{i % 3}" if i < 180 else f"filler-{i}"},
            }
            for i in range(offset, offset + 2_000)
        ])
    db.records.insert_many([
        {
            "workspace_id": col["workspace_id"], "project_id": col["project_id"],
            "collection_id": target, "deleted_at": deleted, "created_at": start,
            "data": {"business_key": "key-0"},
        }
        for target, deleted in [(sibling["id"], None), (col["id"], start)]
    ])
    base = f"/api/v1/collections/{col['id']}"
    path = base + "/indexes"

    def post(url, payload):
        response = client.post(url, headers=owner, json=payload)
        assert response.status_code == 200, response.json
        return response.json

    def explain(filter_, **options):
        return post(path + "/explain", {
            "filter": filter_, "limit": 25, "execution_stats": True, **options,
        })

    cases = [(name, compact) for name in FILTER for compact in (False, True)]
    before = {(name, compact): explain(FILTER[name], compact=compact) for name, compact in cases}
    candidate = post(path + "/recommend", {"filter": FILTER["in"]})["recommendations"][0]
    assert candidate["keys"] == CREATE["keys"] and candidate["status"] == "candidate"
    preview = post(path, CREATE)
    assert preview["name"] not in db.records.index_information()
    confirm = {
        **CREATE, "dry_run": False, "confirmation_token": preview["confirmation_token"],
    }
    applied = post(path, confirm)
    name = applied["name"]
    assert name == preview["name"] and applied["applied"]
    assert client.post(path, headers=owner, json=confirm).status_code == 409
    catalog = client.get(path, headers=owner).json
    assert next(item for item in catalog["items"] if item["name"] == name)["can_drop"]
    sibling_path = f"/api/v1/collections/{sibling['id']}/indexes"
    sibling_items = client.get(sibling_path, headers=owner).json["items"]
    assert name not in {i["name"] for i in sibling_items}
    assert client.post(
        sibling_path + "/drop", headers=owner, json={"name": name}
    ).status_code == 404

    for operator, compact in cases:
        plan = explain(FILTER[operator], compact=compact)
        baseline = before[operator, compact]
        assert baseline["totalDocsExamined"] > 30_000, baseline
        assert plan["IXSCAN"] and not plan["COLLSCAN"] and not plan["blocking_sort"], plan
        assert name in plan["indexes_used"], plan
        assert plan["nReturned"] == 26 and plan["totalDocsExamined"] <= 30, plan
        assert plan["totalKeysExamined"] <= 35, plan
        assert "key-0" not in str(plan)
        print(
            f"{operator.upper()} compact={compact}: "
            f"{baseline['totalDocsExamined']} -> {plan['totalDocsExamined']} docs, "
            f"{baseline['totalKeysExamined']} -> {plan['totalKeysExamined']} keys, "
            f"{baseline['executionTimeMillis']} -> {plan['executionTimeMillis']} ms"
        )

    query = {"filter": FILTER["in"], "limit": 25}
    first = post(base + "/records/search", query)
    query["cursor"] = first["next_cursor"]
    next_page = post(base + "/records/search", query)
    assert len({row["id"] for row in first["items"] + next_page["items"]}) == 50
    assert all(row["data"]["business_key"] in FILTER["in"]["value"]
               for row in first["items"] + next_page["items"])
    page_plan = explain(FILTER["in"], cursor=first["next_cursor"])
    assert page_plan["IXSCAN"] and not page_plan["blocking_sort"], page_plan
    assert page_plan["totalDocsExamined"] <= 30, page_plan
    print(f"IN page 2: {page_plan['totalDocsExamined']} docs, "
          f"{page_plan['totalKeysExamined']} keys, {page_plan['executionTimeMillis']} ms")
    asc = [{"field": "created_at", "direction": "asc"}]
    assert name in explain(FILTER["eq"], sort=asc)["indexes_used"]

    stats = client.get(path + "/stats", headers=owner).json
    item = next(i for i in stats["items"] if i["name"] == name)
    assert item["size_bytes"] > 0 and item["usage"][0]["ops"] >= 2
    assert all(i["usage"] is None for i in stats["items"] if i["scope"] == "shared")
    drop = post(path + "/drop", {"name": name})
    drop_confirm = {
        "name": name, "dry_run": False, "confirmation_token": drop["confirmation_token"],
    }
    assert client.post(path + "/drop", headers=owner, json=drop_confirm).status_code == 403
    post(path + "/drop", {**drop_confirm, "confirm_name": name})
    assert name not in db.records.index_information()
    assert "_id_" in db.records.index_information()
    assert client.post(path, headers=owner, json=confirm).status_code == 403
    nested = {
        "keys": [{"field": "company.region", "direction": "desc"}], "name": "nested"
    }
    nested_preview = post(path, nested)
    nested_index = post(path, {
        **nested, "dry_run": False, "confirmation_token": nested_preview["confirmation_token"],
    })
    assert db.records.index_information()[nested_index["name"]]["key"] == [
        ("data.company.region", -1)
    ]
    assert db.records.count_documents({}) == 40_002
    actions = {i["action"] for i in ctr.audit_service.list_events(col["workspace_id"])}
    assert {"record_index.create.applied", "record_index.drop.applied"} <= actions
