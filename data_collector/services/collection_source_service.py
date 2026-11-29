"""Select and browse read-only sources without mutating collection records or schemas."""

from __future__ import annotations

import json
from collections.abc import Mapping
from threading import BoundedSemaphore
from typing import Any

from pydantic_core import to_jsonable_python
from pymongo.database import Database

from data_collector.config import Settings
from data_collector.domain.data_sources import ConfiguredSource
from data_collector.domain.exceptions import (
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from data_collector.domain.identities import Actor, Scope
from data_collector.infrastructure.source_adapters import (
    MAX_SOURCE_PAGE_BYTES,
    SourceAdapter,
    build_source_adapter,
)
from data_collector.infrastructure.source_registry import SourceRegistry
from data_collector.services.audit_service import AuditService
from data_collector.services.collection_service import CollectionService
from data_collector.services.query_dsl import decode_cursor_payload, encode_cursor, query_signature

_STORED_MONGO: dict[str, Any] = {
    "id": None,
    "name": "Stored MongoDB records",
    "kind": "builtin_mongodb",
}


class CollectionSourceService:
    def __init__(
        self,
        *,
        settings: Settings,
        db: Database[Any],
        collections: CollectionService,
        audit: AuditService,
        adapters: Mapping[str, SourceAdapter] | None = None,
        registry: SourceRegistry | None = None,
    ) -> None:
        self._settings = settings
        self._registry = registry or SourceRegistry(settings)
        self._bindings = db.collection_source_bindings
        self._collections = collections
        self._audit = audit
        self._adapters = dict(adapters or {})
        self._read_slots = BoundedSemaphore(2)

    def _configured(self, workspace_id: str, source_id: str) -> ConfiguredSource | None:
        definition = self._registry.get(workspace_id, source_id)
        if definition is None or definition.workspace_id != workspace_id:
            return None
        return definition

    def _selected_id(self, workspace_id: str, collection_id: str) -> str | None:
        binding = self._bindings.find_one({"_id": collection_id, "workspace_id": workspace_id})
        value = binding.get("source_id") if binding else None
        return value if isinstance(value, str) else None

    @staticmethod
    def _descriptor(source_id: str, definition: ConfiguredSource) -> dict[str, str]:
        return {"id": source_id, "name": definition.name, "kind": definition.kind}

    def get_selection(self, actor: Actor, collection_id: str) -> dict[str, Any]:
        col = self._collections.get_collection(actor, collection_id, Scope.RECORDS_READ)
        workspace_id = col["workspace_id"]
        source_id = self._selected_id(workspace_id, collection_id)
        if source_id is None:
            return dict(_STORED_MONGO)
        definition = self._configured(workspace_id, source_id)
        if definition is None:
            return {"id": source_id, "name": "Unavailable source", "kind": "unavailable"}
        return self._descriptor(source_id, definition)

    def list_sources(self, actor: Actor, collection_id: str) -> list[dict[str, Any]]:
        col = self._collections.get_collection(actor, collection_id, Scope.COLLECTION_MANAGE)
        return [
            dict(_STORED_MONGO),
            *[
                self._descriptor(source_id, definition)
                for source_id, definition in self._registry.entries(col["workspace_id"]).items()
                if definition.workspace_id == col["workspace_id"]
            ],
        ]

    def select_source(
        self, actor: Actor, collection_id: str, source_id: str | None
    ) -> dict[str, Any]:
        col = self._collections.get_collection(actor, collection_id, Scope.COLLECTION_MANAGE)
        workspace_id = col["workspace_id"]
        if source_id is None:
            self._bindings.delete_one({"_id": collection_id, "workspace_id": workspace_id})
            selection = dict(_STORED_MONGO)
        else:
            definition = self._configured(workspace_id, source_id)
            if definition is None:
                raise NotFoundError("Source not found in this workspace")
            self._bindings.update_one(
                {"_id": collection_id},
                {"$set": {"workspace_id": workspace_id, "source_id": source_id}},
                upsert=True,
            )
            selection = self._descriptor(source_id, definition)
        self._audit.record(
            tenant=workspace_id,
            actor_id=actor.principal_id,
            action="collection.source_select",
            target=f"collection:{collection_id}",
            decision="allow",
            metadata={"source_id": source_id},
        )
        return selection

    def read_page(
        self,
        actor: Actor,
        collection_id: str,
        *,
        expected_source_id: str,
        limit: int,
        cursor: str | None,
    ) -> dict[str, Any]:
        col = self._collections.get_collection(actor, collection_id, Scope.RECORDS_READ)
        workspace_id = col["workspace_id"]
        source_id = self._selected_id(workspace_id, collection_id)
        if source_id is None or source_id != expected_source_id:
            raise ConflictError("The selected source changed. Reload the data source.")
        definition = self._configured(workspace_id, source_id)
        if definition is None:
            raise ServiceUnavailableError("The selected source is no longer configured")

        signature = query_signature(
            workspace_id,
            collection_id,
            {"source": source_id, "configuration": definition.model_dump(mode="json")},
            "external_source",
            "asc",
        )
        secret = self._settings.jwt_secret_key
        position = (
            decode_cursor_payload(cursor=cursor, secret=secret, expected_sig=signature)["v"]
            if cursor
            else None
        )
        if not self._read_slots.acquire(blocking=False):
            raise ServiceUnavailableError("External source reads are busy. Try again shortly.")
        try:
            adapter = self._adapters.get(source_id) or build_source_adapter(
                definition,
                file_root=self._settings.collection_source_file_root,
                max_file_bytes=self._settings.collection_source_max_file_bytes,
            )
            with self._registry.activate(workspace_id, source_id, definition):
                page = adapter.read_page(position=position, limit=limit)
            rows = to_jsonable_python(
                page.rows, bytes_mode="base64", inf_nan_mode="null", fallback=str
            )
            if len(json.dumps(rows, ensure_ascii=False).encode()) > MAX_SOURCE_PAGE_BYTES:
                raise PayloadTooLargeError("The source page is too large. Try a smaller page size.")
        finally:
            self._read_slots.release()

        next_cursor = (
            encode_cursor(secret=secret, sig=signature, sort_value=page.next_position, last_id="")
            if page.next_position is not None
            else None
        )
        if next_cursor and len(next_cursor) > 4096:
            raise ValidationError("The source pagination key is too large")
        return {
            "source": self._descriptor(source_id, definition),
            "items": rows,
            "next_cursor": next_cursor,
        }
