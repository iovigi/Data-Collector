"""Pipeline lifecycle, stable continuation and preservation of stored records."""

from __future__ import annotations

import fakeredis
import mongomock
from data_collector.app import create_app
from data_collector.config import Settings
from data_collector.domain.data_sources import LocalFileSource, PostgreSQLSource


def test_pipeline_dry_run_and_append_only_csv(tmp_path) -> None:
    settings = Settings(
        app_env="test",
        jwt_secret_key="disposable-pipeline-test-signing-key",
        collection_source_file_root=str(tmp_path),
    )
    app = create_app(
        settings,
        mongo_client=mongomock.MongoClient(),
        redis_client=fakeredis.FakeRedis(),
        ensure_indexes=True,
    )
    client = app.test_client()
    container = app.extensions["container"]
    email = "pipelines@example.test"
    password = "SyntheticPipelinePassword2026!"
    container.auth_service.register_user(email, password)
    token = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    headers = {"Authorization": f"Bearer {token.get_json()['access_token']}"}

    def post(path, body, status=201):
        result = client.post("/api/v1/" + path, json=body, headers=headers)
        assert result.status_code == status, result.get_json()
        return result.get_json()

    wid = post("workspaces", {"slug": "etl", "name": "ETL"})["id"]
    root = f"workspaces/{wid}"
    pid = post(root + "/projects", {"slug": "etl", "name": "ETL"})["id"]
    cid = post(f"projects/{pid}/collections", {"slug": "etl", "schema_json": {}})["id"]
    record_root = f"collections/{cid}/records"
    for name in ["one", "two", "three"]:
        post(record_root, {"data": {"name": name}})
    db = container.mongo.db
    snapshot = {
        name: (list(db[name].find()), list(db[name].list_indexes()))
        for name in ("collections", "records")
    }
    settings.collection_sources["csv"] = LocalFileSource(
        kind="local_file",
        format="csv",
        path="out.csv",
        workspace_id=wid,
        name="CSV",
        writable=True,
    )
    original_csv = tmp_path / "out.csv"
    original_csv.write_text("preexisting\n", encoding="utf-8")
    created = post(
        root + "/pipelines",
        {
            "name": "Test copy",
            "collection_id": cid,
            "target_id": "csv",
            "fields": {"name": "name", "id": "@id"},
            "batch_size": 2,
        },
    )
    endpoint = root + f"/pipelines/{created['id']}/runs"
    preview = post(endpoint, {}, 202)
    assert preview["state"] == "completed" and preview["progress"]["succeeded"] == 2
    assert len(list(tmp_path.glob("*.csv"))) == 1
    first = post(endpoint, {"dry_run": False}, 202)
    assert first["state"] == "completed", first
    csv_one = tmp_path / first["output_ref"]["file_name"]
    assert "one" in csv_one.read_text(encoding="utf-8")
    cursor = first["output_ref"]["next_cursor"]
    assert cursor
    post(endpoint, {"dry_run": False}, 409)
    second = post(endpoint, {"dry_run": False, "cursor": cursor}, 202)
    assert second["state"] == "completed" and second["output_ref"]["next_cursor"] is None
    assert "three" in (tmp_path / second["output_ref"]["file_name"]).read_text(encoding="utf-8")
    assert original_csv.read_text(encoding="utf-8") == "preexisting\n"
    assert snapshot == {
        name: (list(db[name].find()), list(db[name].list_indexes()))
        for name in ("collections", "records")
    }
    assert client.get(f"/api/v1/jobs/{second['id']}/result", headers=headers).status_code == 404

    settings.collection_sources["sql"] = PostgreSQLSource(
        kind="postgresql",
        workspace_id=wid,
        name="SQL",
        table="report",
        key="id",
        dsn_env="TEST_READ",
        write_dsn_env="TEST_WRITE",
        allow_schema_changes=True,
    )
    schema_url = root + "/data-sources/sql/schema"
    plan = post(
        schema_url,
        {
            "operation": "create_table",
            "columns": [
                {"name": "id", "type": "integer"},
                {"name": "parent_id", "type": "integer"},
            ],
            "foreign_keys": [
                {"column": "parent_id", "references_table": "parent", "references_column": "id"}
            ],
        },
        200,
    )
    assert not plan["applied"]
    assert 'FOREIGN KEY ("parent_id") REFERENCES "public"."parent" ("id")' in plan["statement"]
    post(schema_url, {"operation": "drop_table", "apply": True}, 422)
