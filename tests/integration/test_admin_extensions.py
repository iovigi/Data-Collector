"""Integration tests for S1 Admin Dashboard backend API extensions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from threading import Event
from time import monotonic, sleep

import fakeredis
import mongomock
import pytest
from data_collector.app import create_app
from data_collector.config import Settings
from data_collector.services.dashboard_record_counts import DashboardRecordCounts


@pytest.fixture
def s1_ctx():
    settings = Settings(
        app_env="test",
        jwt_secret_key="s1-admin-ext-jwt-secret-key-32-bytes!!",
        allowed_origins=["http://localhost:3000"],
    )
    app = create_app(
        settings,
        mongo_client=mongomock.MongoClient(),
        redis_client=fakeredis.FakeRedis(),
        ensure_indexes=True,
    )
    app.config["TESTING"] = True
    ctr = app.extensions["container"]
    u_owner = ctr.auth_service.register_user("owner.s1@example.com", "StrongPassword123!")
    u_colleague = ctr.auth_service.register_user("colleague.s1@example.com", "StrongPassword123!")
    ctr.auth_service.register_user("outsider.s1@example.com", "StrongPassword123!")

    with app.test_client() as client:
        tok_owner = client.post(
            "/api/v1/auth/login",
            json={"email": "owner.s1@example.com", "password": "StrongPassword123!"},
        ).get_json()["access_token"]
        tok_colleague = client.post(
            "/api/v1/auth/login",
            json={"email": "colleague.s1@example.com", "password": "StrongPassword123!"},
        ).get_json()["access_token"]
        tok_outsider = client.post(
            "/api/v1/auth/login",
            json={"email": "outsider.s1@example.com", "password": "StrongPassword123!"},
        ).get_json()["access_token"]
        yield (
            client,
            {"Authorization": f"Bearer {tok_owner}"},
            {"Authorization": f"Bearer {tok_colleague}"},
            {"Authorization": f"Bearer {tok_outsider}"},
            u_owner["id"],
            u_colleague["id"],
        )
    ctr.close()


def test_capabilities_members_invitations_and_last_owner_protection(s1_ctx):
    client, h_owner, h_colleague, h_outsider, owner_id, colleague_id = s1_ctx

    wid = client.post(
        "/api/v1/workspaces", json={"slug": "s1-ws", "name": "S1 WS"}, headers=h_owner
    ).get_json()["id"]

    # Capabilities for owner
    cap = client.get(f"/api/v1/workspaces/{wid}/capabilities", headers=h_owner)
    assert cap.status_code == 200
    assert cap.get_json()["role"] == "owner"
    assert cap.get_json()["features"]["can_create_keys"] is True

    # Invite colleague by email
    inv = client.post(
        f"/api/v1/workspaces/{wid}/invitations",
        json={"email": "colleague.s1@example.com", "role": "viewer"},
        headers=h_owner,
    )
    assert inv.status_code == 201
    inv_id = inv.get_json()["id"]
    inv_token = inv.get_json()["invite_token"]

    # Outsider cannot accept colleague's invitation
    bad_acc = client.post(
        f"/api/v1/invitations/{inv_id}/accept",
        json={"token": inv_token},
        headers=h_outsider,
    )
    assert bad_acc.status_code == 403

    # Colleague accepts invitation
    acc = client.post(
        f"/api/v1/invitations/{inv_id}/accept",
        json={"token": inv_token},
        headers=h_colleague,
    )
    assert acc.status_code == 200
    assert acc.get_json()["role"] == "viewer"

    # Capabilities for viewer colleague
    cap_v = client.get(f"/api/v1/workspaces/{wid}/capabilities", headers=h_colleague).get_json()
    assert cap_v["role"] == "viewer"
    assert cap_v["features"]["can_write_records"] is False
    assert cap_v["features"]["can_create_keys"] is False

    # Cannot remove or demote last owner
    assert (
        client.delete(f"/api/v1/workspaces/{wid}/members/{owner_id}", headers=h_owner).status_code
        == 409
    )
    assert (
        client.patch(
            f"/api/v1/workspaces/{wid}/members/{owner_id}",
            json={"role": "admin"},
            headers=h_owner,
        ).status_code
        == 409
    )

    # Upgrade colleague to editor, then transfer ownership (old owner becomes admin)
    assert (
        client.patch(
            f"/api/v1/workspaces/{wid}/members/{colleague_id}",
            json={"role": "editor"},
            headers=h_owner,
        ).status_code
        == 200
    )
    members = client.get(f"/api/v1/workspaces/{wid}/members", headers=h_owner).get_json()["items"]
    assert len(members) == 2

    xfer = client.post(
        f"/api/v1/workspaces/{wid}/transfer-ownership",
        json={"target_principal_id": colleague_id},
        headers=h_owner,
    )
    assert xfer.status_code == 200
    assert (
        client.get(f"/api/v1/workspaces/{wid}/capabilities", headers=h_colleague).get_json()["role"]
        == "owner"
    )


def test_lifecycle_trash_jobs_audit_saved_queries_webhooks_and_summary(s1_ctx):
    client, h_owner, _, h_outsider, _, _ = s1_ctx
    wid = client.post(
        "/api/v1/workspaces", json={"slug": "life-ws", "name": "Life WS"}, headers=h_owner
    ).get_json()["id"]
    assert (
        client.patch(
            f"/api/v1/workspaces/{wid}", json={"name": "Life Renamed"}, headers=h_owner
        ).status_code
        == 200
    )

    pid = client.post(
        f"/api/v1/workspaces/{wid}/projects",
        json={"slug": "proj-life", "name": "Proj"},
        headers=h_owner,
    ).get_json()["id"]
    assert client.get(f"/api/v1/projects/{pid}", headers=h_owner).status_code == 200
    assert client.get(f"/api/v1/projects/{pid}", headers=h_outsider).status_code == 404
    assert (
        client.patch(
            f"/api/v1/projects/{pid}", json={"name": "Proj 2"}, headers=h_owner
        ).status_code
        == 200
    )
    assert client.post(f"/api/v1/projects/{pid}/archive", headers=h_owner).status_code == 200
    assert client.post(f"/api/v1/projects/{pid}/restore", headers=h_owner).status_code == 200

    cid = client.post(
        f"/api/v1/projects/{pid}/collections",
        json={
            "slug": "trash-col",
            "schema_json": {"type": "object", "properties": {"name": {"type": "string"}}},
            "searchable_fields": ["name"],
        },
        headers=h_owner,
    ).get_json()["id"]

    rid = client.post(
        f"/api/v1/collections/{cid}/records",
        json={"data": {"name": "rec1"}},
        headers=h_owner,
    ).get_json()["id"]
    assert (
        client.delete(
            f"/api/v1/collections/{cid}/records/{rid}",
            json={"expected_version": 1},
            headers=h_owner,
        ).status_code
        == 200
    )

    trash = client.get(f"/api/v1/collections/{cid}/records/trash", headers=h_owner)
    assert trash.status_code == 200
    assert len(trash.get_json()["items"]) == 1

    # Saved query CRUD
    sqid = client.post(
        f"/api/v1/collections/{cid}/saved-queries",
        json={"name": "q1"},
        headers=h_owner,
    ).get_json()["id"]
    assert client.get(f"/api/v1/saved-queries/{sqid}", headers=h_owner).status_code == 200
    assert (
        client.patch(
            f"/api/v1/saved-queries/{sqid}", json={"name": "q1-renamed"}, headers=h_owner
        ).status_code
        == 200
    )
    assert client.delete(f"/api/v1/saved-queries/{sqid}", headers=h_owner).status_code == 200

    # Webhook CRUD + rotate-secret + deliveries
    hid = client.post(
        f"/api/v1/workspaces/{wid}/webhooks",
        json={"name": "wh1", "url": "http://localhost:9999/hook", "events": ["record.created"]},
        headers=h_owner,
    ).get_json()["id"]
    assert (
        client.get(f"/api/v1/workspaces/{wid}/webhooks/{hid}", headers=h_owner).status_code == 200
    )
    assert (
        client.patch(
            f"/api/v1/workspaces/{wid}/webhooks/{hid}",
            json={"status": "disabled"},
            headers=h_owner,
        ).status_code
        == 200
    )
    rot = client.post(f"/api/v1/workspaces/{wid}/webhooks/{hid}/rotate-secret", headers=h_owner)
    assert rot.status_code == 200
    assert "signing_secret" in rot.get_json()
    assert (
        client.get(
            f"/api/v1/workspaces/{wid}/webhooks/{hid}/deliveries", headers=h_owner
        ).status_code
        == 200
    )
    assert (
        client.delete(f"/api/v1/workspaces/{wid}/webhooks/{hid}", headers=h_owner).status_code
        == 200
    )

    # Paginated jobs, paginated audit & dashboard summary
    assert client.get(f"/api/v1/workspaces/{wid}/jobs", headers=h_owner).status_code == 200
    aud = client.get(f"/api/v1/workspaces/{wid}/audit?limit=5", headers=h_owner)
    assert aud.status_code == 200
    assert len(aud.get_json()["items"]) == 5

    summary = client.get(f"/api/v1/workspaces/{wid}/dashboard/summary", headers=h_owner)
    assert summary.status_code == 200
    assert summary.get_json()["counts"]["projects"] == 1


def test_dashboard_job_activity_groups_current_states_by_creation_day(s1_ctx, monkeypatch):
    client, h_owner, _, h_outsider, _, _ = s1_ctx
    wid = client.post(
        "/api/v1/workspaces", json={"slug": "job-charts", "name": "Job charts"}, headers=h_owner
    ).get_json()["id"]
    today = datetime(2026, 11, 29, tzinfo=UTC)
    monkeypatch.setattr("data_collector.services.admin_ext_service.utc_now", lambda: today)
    db = client.application.extensions["container"].mongo.db
    db.jobs.insert_many(
        [
            {"workspace_id": wid, "state": "completed", "created_at": today},
            {"workspace_id": wid, "state": "failed", "created_at": today},
            {
                "workspace_id": wid,
                "state": "running",
                "created_at": today - timedelta(days=29),
            },
            {"workspace_id": wid, "state": "queued", "created_at": today - timedelta(days=30)},
            {"workspace_id": "another-workspace", "state": "completed", "created_at": today},
        ]
    )

    route = f"/api/v1/workspaces/{wid}/dashboard/summary"
    assert client.get(route, headers=h_outsider).status_code == 404
    response = client.get(route, headers=h_owner)
    assert response.status_code == 200
    days = response.get_json()["job_activity"]
    assert len(days) == 30
    assert days[0] == {
        "date": "2026-10-31",
        "running": 1,
        "queued": 0,
        "failed": 0,
        "completed": 0,
        "cancelled": 0,
    }
    assert days[-2]["date"] == "2026-11-28"
    assert sum(value for key, value in days[-2].items() if key != "date") == 0
    assert days[-1] == {
        "date": "2026-11-29",
        "running": 0,
        "queued": 0,
        "failed": 1,
        "completed": 1,
        "cancelled": 0,
    }


def test_dashboard_records_are_independent_and_keep_last_snapshot(s1_ctx, monkeypatch):
    from pymongo.errors import ExecutionTimeout

    client, h_owner, _, h_outsider, _, _ = s1_ctx
    wid = client.post(
        "/api/v1/workspaces", json={"slug": "record-cache", "name": "Records"}, headers=h_owner
    ).get_json()["id"]
    route = f"/api/v1/workspaces/{wid}/dashboard"
    container = client.application.extensions["container"]
    db = container.mongo.db
    now = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr("data_collector.services.dashboard_record_counts.utc_now", lambda: now)
    db.records.insert_many([
        {"workspace_id": wid, "deleted_at": None},
        {"workspace_id": wid},  # Legacy documents without deleted_at are active.
        {"workspace_id": wid, "deleted_at": now},
        {"workspace_id": "another-workspace", "deleted_at": None},
    ])
    count_documents = type(db.records).count_documents
    started, release = Event(), Event()
    calls = []

    def count(collection, *args, **kwargs):
        if collection.name == "records":
            calls.append(args[0])
            started.set()
            assert release.wait(5)
            if len(calls) > 1:
                raise ExecutionTimeout("count timed out")
        return count_documents(collection, *args, **kwargs)

    monkeypatch.setattr(type(db.records), "count_documents", count)

    assert client.get(f"{route}/activity", headers=h_owner).get_json()["counts"]["projects"] == 0
    assert not calls
    assert client.get(f"{route}/records", headers=h_owner).get_json()["status"] == "pending"
    assert started.wait(5)
    assert client.get(f"{route}/records", headers=h_outsider).status_code == 404
    assert client.get(f"{route}/records", headers=h_owner).get_json()["status"] == "pending"
    release.set()

    def await_snapshot(field):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            snapshot = db.dashboard_snapshots.find_one({"_id": f"active-records:{wid}"}) or {}
            if field in snapshot and not db.dashboard_snapshots.find_one(
                {"_id": "active-record-count-refresh"}
            ):
                return snapshot
            sleep(0.01)
        pytest.fail("Background snapshot was not written")

    assert await_snapshot("records_active")["records_active"] == 2
    container.redis.client.flushdb()
    assert DashboardRecordCounts(db).get(wid)["records_active"] == 2

    now += timedelta(minutes=5)
    stale = client.get(f"{route}/records", headers=h_owner).get_json()
    assert stale["status"] == "stale"
    assert stale["records_active"] == 2
    assert stale["as_of"] == (now - timedelta(minutes=5)).isoformat()
    await_snapshot("retry_at")
    assert client.get(f"{route}/records", headers=h_owner).get_json() == stale
    assert len(calls) == 2


def test_dashboard_stuck_jobs_count_only_running_past_worker_timeout(s1_ctx):
    client, h_owner, _, _, _, _ = s1_ctx
    wid = client.post(
        "/api/v1/workspaces", json={"slug": "stuck-jobs", "name": "Jobs"}, headers=h_owner
    ).get_json()["id"]
    db = client.application.extensions["container"].mongo.db
    now = datetime.now(UTC)
    old = now - timedelta(minutes=45)
    db.jobs.insert_many([
        {"workspace_id": wid, "state": "running", "created_at": old, "started_at": old},
        {"workspace_id": wid, "state": "running", "created_at": old},
        {"workspace_id": wid, "state": "running", "created_at": old, "started_at": now},
        {"workspace_id": wid, "state": "queued", "created_at": old},
        {"workspace_id": wid, "state": "completed", "created_at": old},
        {"workspace_id": "other", "state": "running", "created_at": old, "started_at": old},
    ])
    res = client.get(f"/api/v1/workspaces/{wid}/dashboard/activity", headers=h_owner)
    assert res.get_json()["counts"]["jobs_stuck"] == 2


def test_dashboard_traffic_is_workspace_scoped_and_excludes_polling(s1_ctx, monkeypatch):
    client, h_owner, _, h_outsider, _, _ = s1_ctx
    now = 1_800_000_001.0
    monkeypatch.setattr("data_collector.infrastructure.workspace_traffic.time", lambda: now)
    workspace_ids = [
        client.post(
            "/api/v1/workspaces", json={"slug": slug, "name": slug}, headers=h_owner
        ).get_json()["id"]
        for slug in ("traffic-one", "traffic-two")
    ]
    first, second = [f"/api/v1/workspaces/{wid}" for wid in workspace_ids]
    response = client.post(
        f"{first}/projects", json={"slug": "proj-one", "name": "Project"}, headers=h_owner
    )
    assert response.status_code == 201
    project = f"/api/v1/projects/{response.get_json()['id']}"
    assert client.get(project, headers=h_owner).status_code == 200
    assert client.get(f"{second}/projects", headers=h_owner).status_code == 200
    route = f"{first}/dashboard/traffic"
    assert client.get(route, headers=h_outsider).status_code == 404
    assert client.get(f"{first}/dashboard/activity", headers=h_owner).status_code == 200
    assert client.get(route, headers=h_owner).get_json()["active_clients"] == 1

    now += 10
    snapshot = client.get(route, headers=h_owner).get_json()
    assert snapshot["bucket_seconds"] == 10
    assert len(snapshot["series"]) == 30
    assert snapshot["series"][-1]["reads"] == 1
    assert snapshot["series"][-1]["writes"] == 1
    assert client.get(f"{second}/dashboard/traffic", headers=h_owner).get_json()["series"][-1][
        "writes"
    ] == 0

    now += 50
    assert client.get(route, headers=h_owner).get_json()["active_clients"] == 0
