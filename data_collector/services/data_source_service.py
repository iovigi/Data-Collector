"""Authorized configuration and direct provider operations."""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Mapping
from threading import BoundedSemaphore
from typing import Any

from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from data_collector.domain.data_sources import ConfiguredSource, MongoDBSource, SQLSource
from data_collector.domain.exceptions import (
    AuthorizationError,
    NotFoundError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from data_collector.domain.identities import Actor, PrincipalType, Scope
from data_collector.domain.policies import require_workspace_membership
from data_collector.domain.source_indexes import INDEX_METHODS, IndexChange
from data_collector.infrastructure.mongo import MongoManager
from data_collector.infrastructure.provider_files import (
    MAX_FILE_BYTES,
    can_create_file,
    can_read_file,
    create_file,
    read_file,
)
from data_collector.infrastructure.repositories.tenant_repo import (
    UserRepository,
    WorkspaceRepository,
)
from data_collector.infrastructure.source_adapters import (
    MongoDBAdapter,
    SourceAdapter,
    build_source_adapter,
)
from data_collector.infrastructure.source_indexes import change_index, list_indexes
from data_collector.infrastructure.source_registry import SourceRegistry
from data_collector.infrastructure.sql_sources import insert_rows
from data_collector.services.audit_service import AuditService
from data_collector.services.query_dsl import decode_cursor_payload, encode_cursor, query_signature


class DataSourceService:
    def __init__(
        self,
        registry: SourceRegistry,
        workspaces: WorkspaceRepository,
        users: UserRepository,
        mongo: MongoManager,
        active_mongo_uri: str,
        audit: AuditService,
        adapters: Mapping[str, SourceAdapter] | None = None,
    ) -> None:
        self.registry = registry
        self._workspaces = workspaces
        self._users = users
        self._mongo = mongo
        self._active_mongo_uri = active_mongo_uri
        self._audit = audit
        self._adapters = dict(adapters or {})
        self._slots = BoundedSemaphore(4)

    def _permission(self, actor: Actor, workspace: str, scope: Scope) -> None:
        role = self._workspaces.get_membership_role(workspace, actor.principal_id)
        require_workspace_membership(actor, workspace, role, scope)
        if actor.allowed_collection_ids is not None:
            raise AuthorizationError("This operation requires workspace-wide source access")

    def _descriptor(self, sid: str, source: ConfiguredSource) -> dict[str, Any]:
        properties = source.model_dump(
            exclude={
                "workspace_id",
                "dsn_env",
                "write_dsn_env",
                "admin_dsn_env",
                "uri_env",
                "write_uri_env",
                "connection_env",
                "credentials_env",
            }
        )
        return {
            "id": sid,
            **properties,
            "row_writes": self._row_writes(source),
            "index_inspection": isinstance(source, SQLSource)
            or (
                isinstance(source, MongoDBSource)
                and source.database != self.registry.settings.mongodb_db
            ),
            "file_read": can_read_file(source),
            "file_create": can_create_file(source),
        }

    def list_sources(self, actor: Actor, workspace: str) -> list[dict[str, Any]]:
        self._permission(actor, workspace, Scope.RECORDS_READ)
        return [
            self._descriptor(sid, source)
            for sid, source in self.registry.entries(workspace).items()
        ]

    def save(
        self,
        actor: Actor,
        workspace: str,
        sid: str,
        definition: dict[str, Any],
        credentials: dict[str, str],
    ) -> dict[str, Any]:
        self._permission(actor, workspace, Scope.SOURCES_MANAGE)
        source = self.registry.save(workspace, sid, definition, credentials)
        self._audit.record(
            tenant=workspace,
            actor_id=actor.principal_id,
            action="source.config_save",
            target=f"source:{sid}",
            decision="allow",
        )
        return self._descriptor(sid, source)

    def reset(self, actor: Actor, workspace: str, sid: str) -> None:
        self._permission(actor, workspace, Scope.SOURCES_MANAGE)
        self.registry.delete(workspace, sid)
        self._audit.record(
            tenant=workspace,
            actor_id=actor.principal_id,
            action="source.config_reset",
            target=f"source:{sid}",
            decision="allow",
        )

    def _source(self, actor: Actor, workspace: str, sid: str, scope: Scope) -> ConfiguredSource:
        self._permission(actor, workspace, scope)
        source = self.registry.get(workspace, sid)
        if source is None:
            raise NotFoundError("Data source not found")
        return source

    def _row_writes(self, source: ConfiguredSource) -> bool:
        return bool(
            (isinstance(source, SQLSource) and source.write_dsn_env)
            or (
                isinstance(source, MongoDBSource)
                and source.write_uri_env
                and source.database != self.registry.settings.mongodb_db
            )
        )

    def _index_methods(self, source: ConfiguredSource) -> tuple[str, ...]:
        if (
            isinstance(source, SQLSource | MongoDBSource)
            and source.allow_schema_changes
            and self._row_writes(source)
        ):
            return INDEX_METHODS[source.kind]
        return ()

    def indexes(self, actor: Actor, workspace: str, sid: str) -> dict[str, Any]:
        source = self._source(actor, workspace, sid, Scope.RECORDS_READ)
        if not isinstance(source, SQLSource | MongoDBSource):
            raise ValidationError("Indexes are available on database sources")
        if (
            isinstance(source, MongoDBSource)
            and source.database == self.registry.settings.mongodb_db
        ):
            raise AuthorizationError("Indexes on the managed MongoDB database are deployment-wide")
        with self.registry.activate(workspace, sid, source):
            return {"items": list_indexes(source), "methods": self._index_methods(source)}

    def index_change(
        self, actor: Actor, workspace: str, sid: str, request: IndexChange
    ) -> dict[str, Any]:
        source = self._source(actor, workspace, sid, Scope.SOURCES_MANAGE)
        if not isinstance(source, SQLSource | MongoDBSource) or not self._index_methods(source):
            raise AuthorizationError("Index changes are disabled on this source")
        with self.registry.activate(workspace, sid, source):
            steps = change_index(source, request)
        if request.apply:
            self._audit.record(
                tenant=workspace,
                actor_id=actor.principal_id,
                action=f"source.index_{request.operation}",
                target=f"source:{sid}",
                decision="allow",
                metadata={
                    "existing_name": request.existing_name,
                    "new_name": request.definition.name if request.definition else None,
                },
            )
        return {"steps": steps, "applied": request.apply}

    def rows(
        self, actor: Actor, workspace: str, sid: str, *, limit: int, cursor: str | None
    ) -> dict:
        source = self._source(actor, workspace, sid, Scope.RECORDS_READ)
        if not 1 <= limit <= 50:
            raise ValidationError("Choose a page size from 1 to 50")
        signature = query_signature(
            workspace, sid, {"definition": source.model_dump(mode="json")}, "direct_source", "asc"
        )
        secret = self.registry.settings.jwt_secret_key
        position = (
            decode_cursor_payload(cursor=cursor, secret=secret, expected_sig=signature)["v"]
            if cursor
            else None
        )
        if not self._slots.acquire(blocking=False):
            raise ServiceUnavailableError("Source connections are busy")
        try:
            with self.registry.activate(workspace, sid, source):
                adapter = self._adapters.get(sid) or build_source_adapter(
                    source,
                    file_root=self.registry.settings.collection_source_file_root,
                    max_file_bytes=self.registry.settings.collection_source_max_file_bytes,
                )
                page = adapter.read_page(position=position, limit=limit)
        finally:
            self._slots.release()
        next_cursor = (
            encode_cursor(secret=secret, sig=signature, sort_value=page.next_position, last_id="")
            if page.next_position is not None
            else None
        )
        if next_cursor and len(next_cursor) > 4096:
            raise ValidationError("The pagination key is too large")
        return {"items": page.rows, "next_cursor": next_cursor}

    def append_rows(
        self, actor: Actor, workspace: str, sid: str, rows: list[dict[str, Any]]
    ) -> dict:
        source = self._source(actor, workspace, sid, Scope.RECORDS_WRITE)
        if not self._row_writes(source):
            raise AuthorizationError("Record writes are disabled on this source")
        if not 1 <= len(rows) <= 100:
            raise ValidationError("Supply 1 to 100 rows")
        try:
            size = len(json.dumps(rows, ensure_ascii=False, allow_nan=False).encode())
        except (TypeError, ValueError) as exc:
            raise ValidationError("Records must contain valid JSON values") from exc
        if size > MAX_FILE_BYTES:
            raise PayloadTooLargeError("The record batch exceeds the 512 KiB size limit")
        columns = list(rows[0])
        keys = set(columns)
        if (
            not 1 <= len(columns) <= 50
            or any(not re.fullmatch(r"[\w-]{1,63}", name) for name in columns)
            or any(set(row) != keys for row in rows)
        ):
            raise ValidationError("Every row must have the same valid column names")
        if isinstance(source, SQLSource):
            if source.key not in keys:
                raise ValidationError("Include the configured destination key")
            if any(isinstance(v, (list, dict)) for row in rows for v in row.values()):
                raise ValidationError("Encode SQL structured values as JSON strings")
        elif isinstance(source, MongoDBSource) and "_id" not in keys:
            raise ValidationError("Include a unique _id for each document")
        values = [tuple(row[name] for name in columns) for row in rows]
        if not self._slots.acquire(blocking=False):
            raise ServiceUnavailableError("Source connections are busy")
        try:
            with self.registry.activate(workspace, sid, source):
                if isinstance(source, SQLSource):
                    insert_rows(source, columns, values)
                elif isinstance(source, MongoDBSource):
                    MongoDBAdapter(source).insert_rows(columns, values)
        finally:
            self._slots.release()
        self._audit.record(
            tenant=workspace,
            actor_id=actor.principal_id,
            action="source.append",
            target=f"source:{sid}",
            decision="allow",
            metadata={"rows": len(rows)},
        )
        return {"inserted": len(rows)}

    def get_file(self, actor: Actor, workspace: str, sid: str, max_bytes: int) -> dict:
        source = self._source(actor, workspace, sid, Scope.RECORDS_READ)
        if not 1 <= max_bytes <= MAX_FILE_BYTES:
            raise ValidationError("Invalid maximum file size")
        if not self._slots.acquire(blocking=False):
            raise ServiceUnavailableError("Source connections are busy")
        try:
            with self.registry.activate(workspace, sid, source):
                content = read_file(
                    source, self.registry.settings.collection_source_file_root, max_bytes
                )
        finally:
            self._slots.release()
        return {"content_base64": base64.b64encode(content).decode("ascii"), "bytes": len(content)}

    def put_file(
        self, actor: Actor, workspace: str, sid: str, content: str, name: str | None
    ) -> dict:
        source = self._source(actor, workspace, sid, Scope.RECORDS_WRITE)
        if len(content) > ((MAX_FILE_BYTES + 2) // 3) * 4:
            raise ValidationError("The upload is too large")
        try:
            raw = base64.b64decode(content, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValidationError("File content must be base64") from exc
        if not self._slots.acquire(blocking=False):
            raise ServiceUnavailableError("Source connections are busy")
        try:
            with self.registry.activate(workspace, sid, source):
                file_id = create_file(
                    source, self.registry.settings.collection_source_file_root, name, raw
                )
        finally:
            self._slots.release()
        self._audit.record(
            tenant=workspace,
            actor_id=actor.principal_id,
            action="source.file_create",
            target=f"source:{sid}",
            decision="allow",
            metadata={"bytes": len(raw)},
        )
        return {"file": file_id, "bytes": len(raw)}

    def require_superadmin(self, actor: Actor) -> None:
        if (
            actor.principal_type != PrincipalType.USER
            or actor.workspace_id is not None
            or actor.is_mcp
            or actor.scopes is not None
        ):
            raise AuthorizationError("Use a deployment administrator session")
        user = self._users.find_by_id(actor.principal_id)
        if user is None or user.get("is_superadmin") is not True:
            raise AuthorizationError("Deployment administrator privileges required")

    def mongo_status(self, actor: Actor) -> dict[str, Any]:
        self.require_superadmin(actor)
        override = self.registry.mongo_override()
        desired = override or self.registry.settings.mongodb_uri
        return {
            "overridden": override is not None,
            "restart_required": desired != self._active_mongo_uri,
        }

    def stage_mongo(self, actor: Actor, uri: str | None) -> dict[str, Any]:
        self.require_superadmin(actor)
        current = self._active_mongo_uri
        candidate = uri or self.registry.settings.mongodb_uri
        if uri is not None:
            self.registry.validate_credential("mongodb", uri)
        if candidate != current:
            connection: MongoClient[Any]
            try:
                hello = self._mongo.client.admin.command("hello")
                identity = hello.get("topologyVersion", {}).get("processId")
                with MongoClient(
                    candidate, timeoutMS=5000, serverSelectionTimeoutMS=3000
                ) as connection:
                    remote = connection.admin.command("hello")
                    if (
                        not identity
                        or remote.get("topologyVersion", {}).get("processId") != identity
                    ):
                        raise ValidationError(
                            "The new connection must reach the same MongoDB server"
                        )
                    database: Database[Any] = connection[self.registry.settings.mongodb_db]
                    # Confirm access to the live account catalog through the candidate credentials.
                    database.users.find_one({}, {"_id": 1})
            except (PyMongoError, ValueError) as exc:
                raise ValidationError(
                    "Could not verify the MongoDB connection and existing database"
                ) from exc
        self.registry.set_mongo_override(uri)
        self._audit.record(
            tenant=None,
            actor_id=actor.principal_id,
            action="deployment.mongo_stage",
            target="deployment:mongodb",
            decision="allow",
            metadata={"override": uri is not None},
        )
        return self.mongo_status(actor)
