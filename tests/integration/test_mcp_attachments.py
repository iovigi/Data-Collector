"""MCP original-byte downloads over a real HTTP connection."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Thread
from urllib.parse import urlsplit
from uuid import uuid4

import fakeredis
import httpx
import mongomock
import pytest
import uvicorn
from bson import ObjectId
from data_collector.app import create_app
from data_collector.config import Settings
from data_collector.container import Container, build_container
from data_collector.domain.entities import utc_now
from data_collector.domain.identities import Actor, PrincipalType
from data_collector.mcp.server_http import create_mcp_http_app
from data_collector.mcp.server_stdio import BoundedStdin
from gridfs import GridFS
from pymongo import MongoClient

MONGODB_URI = os.getenv("DC_TEST_MONGODB_URI")
UUID_MIME = "application/octet-stream"
RPC_ACCEPT = "application/json, text/event-stream"
SAMPLE = b"%PDF-1.7\n"
BLOCK = SAMPLE + bytes(range(256)) * 255
SIZES = [100_000, 256_000, 1_000_000, 10_000_000, 100_000_000]


def contents(size: int) -> Iterator[bytes]:
    while size > 0:
        yield BLOCK[:size]
        size -= len(BLOCK)


def attachment_settings() -> Settings:
    return Settings(
        app_env="test",
        jwt_secret_key="attachment-test-key-with-sufficient-length",
        mcp_max_request_bytes=4096,
        mcp_attachment_concurrency=4,
    )


def seed(container: Container) -> tuple[Actor, str, str, dict]:
    user = container.auth_service.register_user("attachments@example.test", "TestPassword123456!")
    owner = Actor(str(user["id"]), PrincipalType.USER)
    ws = container.collection_service.create_workspace(owner, slug="dev-art-solutions", name="Dev")
    proj = container.collection_service.create_project(
        owner, ws["id"], slug="default-project", name="Default"
    )
    col = container.collection_service.create_collection(
        owner,
        proj["id"],
        slug="marketing-audit",
        schema_json={
            "properties": {
                "private_note": {"type": "string", "writeOnly": True},
                "nested": {
                    "type": "array",
                    "items": {"properties": {"private_note": {"x-sensitive": True}}},
                },
            },
        },
        searchable_fields=["business"],
    )
    token = container.auth_service.create_api_key(
        owner,
        workspace_id=ws["id"],
        name="Record-only key",
        scopes=["records:read"],
        allowed_collection_ids=[col["id"]],
    )
    return owner, ws["id"], col["id"], token


def insert(container: Container, cid: str, data: dict) -> str:
    col = container.collections.get_by_id(cid)
    assert col is not None
    oid = container.mongo.db.records.insert_one(
        {
            "workspace_id": col["workspace_id"],
            "project_id": col["project_id"],
            "collection_id": cid,
            "version": 1,
            "deleted_at": None,
            "created_at": utc_now(),
            "data": data,
        }
    ).inserted_id
    return str(oid)


def rpc(
    client: httpx.Client,
    key: str,
    name: str,
    args: dict,
    *,
    allow_error: bool = False,
) -> dict:
    response = client.post(
        "/mcp",
        headers={"X-API-Key": key, "Accept": RPC_ACCEPT},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        },
    )
    response.raise_for_status()
    reply = response.json()
    assert "result" in reply, reply
    result = reply["result"]["structuredContent"]
    if not allow_error:
        assert result["ok"], result
    return result


@pytest.fixture(params=["mock", "mongo"])
def attachment_http(request, tmp_path):
    kind = request.param
    if kind == "mongo" and not MONGODB_URI:
        pytest.skip("Set DC_TEST_MONGODB_URI for real MongoDB and 100 MB GridFS coverage")
    dbname = f"dc_attachments_test_{uuid4().hex}"
    mongo = MongoClient(MONGODB_URI) if kind == "mongo" else mongomock.MongoClient()
    redis = fakeredis.FakeRedis()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
    settings = attachment_settings().model_copy(
        update={
            "mongodb_db": dbname,
            "mcp_public_url": origin + "/mcp",
            "storage_dir": str(tmp_path),
        }
    )
    container = build_container(settings, mongo_client=mongo, redis_client=redis)
    owner, wid, cid, token = seed(container)
    server = uvicorn.Server(
        uvicorn.Config(
            create_mcp_http_app(
                settings, container=container, stateless_http=True, json_response=True
            ),
            log_level="warning",
            access_log=False,
        )
    )
    process = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    process.start()
    try:
        until = time.monotonic() + 10
        while not server.started and time.monotonic() < until:
            time.sleep(0.01)
        assert server.started
        with httpx.Client(base_url=origin, timeout=30) as client:
            yield kind, container, client, owner, wid, cid, token, redis
    finally:
        server.should_exit = True
        process.join(timeout=10)
        listener.close()
        mongo.drop_database(dbname)
        container.close()


def test_original_download_sizes_and_integrity(attachment_http):
    backend, container, client, _, wid, cid, token, _ = attachment_http
    key = token["api_key"]
    for size in SIZES:
        digest = hashlib.sha256()
        if size == SIZES[-1]:
            if backend == "mock":
                continue
            rid = insert(container, cid, {"business": "Fixture"})
            project = container.collections.get_by_id(cid)["project_id"]
            file_id = ObjectId()
            with GridFS(container.mongo.db).new_file(
                _id=file_id,
                filename="100 MB.bin",
                metadata={
                    "workspace_id": wid,
                    "project_id": project,
                    "collection_id": cid,
                    "record_id": rid,
                    "field": "pdf_base64",
                    "mime_type": UUID_MIME,
                },
            ) as file:
                for block in contents(size):
                    digest.update(block)
                    file.write(block)
            container.mongo.db.records.update_one(
                {"_id": ObjectId(rid)},
                {"$set": {"data.pdf_base64": {"storage": "gridfs", "file_id": str(file_id)}}},
            )
            expected_filename = "100 MB.bin"
        else:
            original = b"".join(contents(size))
            digest.update(original)
            expected_filename = "Диагностика.pdf"
            rid = insert(
                container,
                cid,
                {
                    "business": "Fixture",
                    "pdf_base64": base64.encodebytes(original).decode("ascii"),
                    "pdf_filename": expected_filename,
                    "pdf_mime_type": "application/pdf",
                },
            )
        args = {"collection_id": cid, "record_id": rid, "field": "pdf_base64"}
        description = rpc(client, key, "dc_download_attachment", args)
        assert description["filename"] == expected_filename
        assert description["size"] == size and description["sha256"] == digest.hexdigest()
        assert "content_base64" not in description
        url = description["download_url"]
        with client.stream("GET", url) as response:
            assert response.status_code == 200 and int(response.headers["Content-Length"]) == size
            streamed = hashlib.sha256()
            for chunk in response.iter_bytes(chunk_size=65_536):
                streamed.update(chunk)
            assert streamed.hexdigest() == description["sha256"]

        offset = size - 37
        part = rpc(
            client,
            key,
            "dc_read_attachment_chunk",
            {
                **args,
                "offset": offset,
                "chunk_size": 1024,
                "record_version": 1,
            },
        )
        ending = client.get(url, headers={"Range": "bytes=-37"})
        assert ending.status_code == 206
        assert ending.headers["Content-Range"] == f"bytes {offset}-{size - 1}/{size}"
        assert ending.content == base64.b64decode(part["content_base64"])
        assert part["remaining_bytes"] == 0 and part["next_offset"] is None
        assert client.get(url, headers={"Range": f"bytes={size}-"}).status_code == 416

        if size == SIZES[-2]:
            # Close a response before consuming its body and resume concurrently.
            with client.stream("GET", url) as partial:
                first = next(partial.iter_bytes(chunk_size=4096))

            def ranged(start: int, link: str = url) -> bytes:
                result = client.get(link, headers={"Range": f"bytes={start}-{start + 4095}"})
                assert result.status_code == 206
                return result.content

            with ThreadPoolExecutor(max_workers=2) as pool:
                resent, resumed = pool.map(ranged, [0, 4096])
            assert resent == first
            assert resumed == original[4096:8192]

    assert (
        container.mongo.db.audit_events.count_documents(
            {
                "tenant": wid,
                "action": "attachment.download",
            }
        )
        >= len(SIZES) - 1
    )


def test_projected_fields_permissions_versions_and_expiry(attachment_http):
    _, container, client, owner, wid, cid, token, redis = attachment_http
    key = token["api_key"]
    payload = b"".join(contents(300_000))
    text = "София 🚀" * 8000
    rid = insert(
        container,
        cid,
        {
            "business": "Kremena Studio",
            "pdf_base64": base64.b64encode(payload).decode("ascii"),
            "private_note": "hidden",
            "nested": [{"value": "visible", "private_note": "nested hidden"}],
            "dynamic text": text,
        },
    )
    record = {"collection_id": cid, "record_id": rid}
    field = {**record, "field": "pdf_base64"}
    metadata = rpc(client, key, "dc_get_record_metadata", record)
    assert "data" not in metadata and "pdf_base64" in metadata["fields"]
    assert "private_note" not in metadata["fields"]
    listed = rpc(client, key, "dc_list_record_attachments", record)
    assert [item["sha256"] for item in listed["items"]] == [hashlib.sha256(payload).hexdigest()]
    result = rpc(
        client,
        key,
        "dc_get_record_fields",
        {
            **record,
            "fields": ["business", "nested.0.value", "dynamic text", "pdf_base64"],
        },
    )
    assert base64.b64decode(result["fields"]["pdf_base64"]) == payload
    assert result["fields"]["nested.0.value"] == "visible"
    assert result["fields"]["dynamic text"] == text
    denied = rpc(
        client,
        key,
        "dc_get_record_fields",
        {
            **record,
            "fields": ["nested.0.private_note"],
        },
        allow_error=True,
    )
    assert denied["error"]["code"] == "FORBIDDEN"
    discovered = rpc(
        client,
        key,
        "dc_search_records",
        {
            "collection_id": cid,
            "limit": 1,
        },
    )["items"][0]
    assert discovered["data"]["business"] == "Kremena Studio"
    assert "pdf_base64" in discovered["omitted_fields"]
    assert "private_note" not in discovered["data"]

    split = rpc(
        client,
        key,
        "dc_read_field_chunk",
        {
            **record,
            "field": "dynamic text",
            "offset": 1,
            "chunk_size": 128,
        },
    )
    assert base64.b64decode(split["content_base64"]) == text.encode()[1:129]
    assert split["sha256"] == hashlib.sha256(text.encode()).hexdigest()

    array_chunk = rpc(client, key, "dc_read_field_chunk", {**record, "field": "nested"})
    assert array_chunk["encoding"] == "json-utf-8"
    assert json.loads(base64.b64decode(array_chunk["content_base64"])) == [{"value": "visible"}]

    container.mcp_response_settings.set(4096)
    capped = rpc(
        client,
        key,
        "dc_get_record_fields",
        {
            **record,
            "fields": ["pdf_base64"],
        },
        allow_error=True,
    )
    assert capped["error"]["details"] == [{"max_bytes": 4096, "reason": "response_budget"}]
    versioned_chunk = rpc(
        client,
        key,
        "dc_read_attachment_chunk",
        {
            **field,
            "offset": 417,
            "chunk_size": 1024,
            "record_version": 1,
        },
    )
    assert base64.b64decode(versioned_chunk["content_base64"]) == payload[417:1441]
    container.mcp_response_settings.set(None)

    large_request = client.post(
        "/mcp",
        headers={"X-API-Key": key, "Accept": RPC_ACCEPT, "Content-Type": "application/json"},
        content=iter([b"?" * 3000, b"?" * 3000]),
    )
    assert large_request.status_code == 413

    without_scope = container.auth_service.create_api_key(
        owner,
        workspace_id=wid,
        name="No record reads",
        scopes=["collection:read"],
    )
    assert (
        rpc(client, without_scope["api_key"], "dc_download_attachment", field, allow_error=True)[
            "error"
        ]["code"]
        == "FORBIDDEN"
    )
    restricted = container.auth_service.create_api_key(
        owner,
        workspace_id=wid,
        name="Different collection",
        scopes=["records:read"],
        allowed_collection_ids=[str(ObjectId())],
    )
    denial = rpc(client, restricted["api_key"], "dc_download_attachment", field, allow_error=True)
    assert denial["error"]["code"] == "FORBIDDEN"

    other = container.collection_service.create_workspace(owner, slug="other", name="Other")
    other_key = container.auth_service.create_api_key(
        owner,
        workspace_id=other["id"],
        name="Other workspace",
        scopes=["records:read"],
    )
    denial = rpc(client, other_key["api_key"], "dc_download_attachment", field, allow_error=True)
    assert denial["error"]["code"] == "NOT_FOUND"
    assert (
        rpc(client, key, "dc_create_export_job", {"collection_id": cid}, allow_error=True)["error"][
            "code"
        ]
        == "FORBIDDEN"
    )

    info = rpc(client, key, "dc_download_attachment", field)
    secret = urlsplit(info["download_url"]).path.rsplit("/", 1)[1]
    lease_key = container.record_attachments._capability_key(secret)
    assert redis.ttl(lease_key) > 0
    redis.expire(lease_key, 0)
    assert client.get(info["download_url"]).status_code == 404

    revision = rpc(client, key, "dc_download_attachment", field)
    container.mongo.db.records.update_one({"_id": ObjectId(rid)}, {"$inc": {"version": 1}})
    assert client.get(revision["download_url"]).status_code == 409
    active = rpc(client, key, "dc_download_attachment", field)
    container.api_keys.revoke(wid, token["id"])
    assert client.get(active["download_url"]).status_code == 401


def test_deployment_settings_authorization_and_reset(tmp_path):
    settings = attachment_settings().model_copy(update={"storage_dir": str(tmp_path)})
    app = create_app(
        settings, mongo_client=mongomock.MongoClient(), redis_client=fakeredis.FakeRedis()
    )
    ctr = app.extensions["container"]
    ctr.auth_service.bootstrap_admin("admin@example.test", "TestPassword123456!")
    ctr.auth_service.register_user("ordinary@example.test", "TestPassword123456!")
    with app.test_client() as client:

        def headers(email: str) -> dict[str, str]:
            login = client.post(
                "/api/v1/auth/login",
                json={
                    "email": email,
                    "password": "TestPassword123456!",
                },
            )
            return {"Authorization": f"Bearer {login.get_json()['access_token']}"}

        route = "/api/v1/deployment/mcp"
        user_headers = headers("ordinary@example.test")
        admin_headers = headers("admin@example.test")
        assert client.get(route, headers=user_headers).status_code == 403
        assert (
            client.put(route, json={"max_output_bytes": 2048}, headers=admin_headers).status_code
            == 422
        )
        assert (
            client.put(route, json={"max_output_bytes": 0}, headers=admin_headers).status_code
            == 200
        )
        assert ctr.mcp_response_settings.limit() == settings.mcp_json_safety_bytes
        assert (
            client.put(
                route,
                json={"max_output_bytes": None},
                headers=admin_headers,
            ).get_json()["override"]
            is None
        )
        assert ctr.mcp_response_settings.limit() == settings.mcp_max_output_bytes
        writes = route + "/oauth-writes"
        assert client.put(writes, json={"enabled": True}, headers=user_headers).status_code == 403
        invalid = client.put(writes, json={"enabled": "true"}, headers=admin_headers)
        assert invalid.status_code == 422
        assert client.put(
            writes, json={"enabled": True}, headers=admin_headers
        ).get_json()["oauth_writes_enabled"]
        assert client.get(route, headers=admin_headers).get_json()["oauth_writes_override"] is True
        assert ctr.mcp_response_settings.limit() == settings.mcp_max_output_bytes
        assert client.put(
            writes, json={"enabled": None}, headers=admin_headers
        ).get_json()["oauth_writes_override"] is None

    ctr.close()


async def test_stdio_oversized_input_closes_after_last_complete_frame():
    stdin = BoundedStdin(BytesIO(b"{}\n" + b"x" * 8 + b"\n{}\n"), 4)
    assert [frame async for frame in stdin] == ["{}\n"]
