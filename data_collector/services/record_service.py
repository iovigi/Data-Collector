"""Record CRUD, schema validation, optimistic concurrency, safe search, and idempotency."""

from __future__ import annotations

import hashlib
import json
import time
import unicodedata
from dataclasses import dataclass
from threading import BoundedSemaphore
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as JsonSchemaValidationError
from pymongo.errors import ExecutionTimeout

from data_collector.config import Settings
from data_collector.domain.exceptions import (
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    QueryNotIndexedError,
    ServiceUnavailableError,
    ValidationError,
)
from data_collector.domain.identities import Actor, Scope
from data_collector.domain.record_fields import (
    checked_path,
    field_readable,
    redact_data,
    value_at,
)
from data_collector.infrastructure.crypto import hash_token
from data_collector.infrastructure.logging import get_request_id
from data_collector.infrastructure.repositories.base import serialize_doc
from data_collector.infrastructure.repositories.record_repo import RecordPageQuery, RecordRepository
from data_collector.infrastructure.repositories.tenant_repo import IdempotencyRepository
from data_collector.services.audit_service import AuditService
from data_collector.services.collection_service import CollectionService
from data_collector.services.query_dsl import (
    compile_filter,
    compile_projection,
    decode_cursor,
    encode_cursor,
    iter_filter_predicates,
    mongo_field_name,
    parse_iso_datetime,
    query_signature,
    validate_field_name,
)
from data_collector.services.search_planner import plan_search

_RESERVED_DATA_KEYS = frozenset(
    {"_id", "workspace_id", "project_id", "collection_id", "created_at", "created_by"}
)


_TEXT_SCAN_BATCH_SIZE = 200
_MAX_TEXT_QUERY_LENGTH = 200


def _fold_text(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def _contains_text(value: Any, needle: str) -> bool:
    if isinstance(value, str):
        return needle in _fold_text(value)
    if isinstance(value, dict):
        return any(_contains_text(child, needle) for child in value.values())
    if isinstance(value, list):
        return any(_contains_text(child, needle) for child in value)
    return False


def _sanitize_data_keys(data: dict[str, Any]) -> None:
    for k, v in data.items():
        if (
            str(k).startswith("$")
            or "." in str(k)
            or str(k) in {"__proto__", "constructor", "prototype"}
        ):
            raise ValidationError(f"Disallowed key '{k}' in record data")
        if isinstance(v, dict):
            _sanitize_data_keys(v)


def _validate_against_collection_schema(schema_json: dict[str, Any], data: dict[str, Any]) -> None:
    if not isinstance(data, dict):
        raise ValidationError("Record data must be a JSON object")
    _sanitize_data_keys(data)
    if not schema_json:
        return
    try:
        Draft202012Validator(schema_json).validate(data)
    except JsonSchemaValidationError as exc:
        path = ".".join(str(p) for p in exc.absolute_path) or "data"
        raise ValidationError(
            f"Record failed schema validation: {exc.message}",
            details=[{"path": path, "reason": exc.message}],
        ) from exc


def filterable_fields_for_collection(col: dict[str, Any]) -> set[str] | None:
    """Use an explicit filter policy when present, preserving legacy defaults."""
    schema = col.get("schema_json") or {}
    filterable = schema.get("x-filterable-fields")
    if isinstance(filterable, list):
        return {
            field for field in filterable if isinstance(field, str) and field_readable(col, field)
        }
    props = schema.get("properties")
    searchable = set(col.get("searchable_fields") or [])
    if isinstance(props, dict):
        searchable.update(props)
    if not searchable:
        return None
    return {field for field in searchable if field_readable(col, field)}


@dataclass(frozen=True)
class PreparedRecordSearch:
    query: RecordPageQuery
    sort_field: str
    signature: str
    max_time_ms: int


class RecordService:
    def __init__(
        self,
        *,
        settings: Settings,
        collections: CollectionService,
        records: RecordRepository,
        idempotency: IdempotencyRepository,
        audit: AuditService,
    ) -> None:
        self._settings = settings
        self._text_scan_slots = BoundedSemaphore(2)
        self._collections = collections
        self._records = records
        self._idempotency = idempotency
        self._audit = audit

    def create_record(
        self,
        actor: Actor,
        collection_id: str,
        data: dict[str, Any],
        *,
        source_type: str = "api",
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        col = self._collections.get_collection(
            actor, collection_id, required_scope=Scope.RECORDS_WRITE
        )
        ws_id = col["workspace_id"]
        proj_id = col["project_id"]

        if idempotency_key:
            key_hash = hash_token(idempotency_key)
            digest = hashlib.sha256(
                json.dumps(data, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
            existing = self._idempotency.get(f"{ws_id}:{collection_id}", "POST", "create", key_hash)
            if existing is not None:
                if existing["request_digest"] != digest:
                    raise ConflictError("Idempotency-Key reused with different payload")
                return dict(existing["response_body"]), True

        _validate_against_collection_schema(col.get("schema_json", {}), data)
        rec = self._records.insert_one(
            workspace_id=ws_id,
            project_id=proj_id,
            collection_id=collection_id,
            data=data,
            created_by=actor.principal_id,
            source={"type": source_type, "request_id": get_request_id()},
        )
        if idempotency_key:
            self._idempotency.save(
                scope=f"{ws_id}:{collection_id}",
                method="POST",
                path="create",
                key_hash=key_hash,
                request_digest=digest,
                status_code=201,
                response_body=rec,
            )
        self._audit.record(
            tenant=ws_id,
            actor_id=actor.principal_id,
            action="record.create",
            target=f"record:{rec['id']}",
            decision="allow",
        )
        return rec, False

    def existing_keys(
        self, actor: Actor, collection_id: str, key: str, values: list[str]
    ) -> list[str]:
        """The values of `key` that an active record of the collection holds,
        so a producer can leave out what was delivered before."""
        col = self._collections.get_collection(
            actor, collection_id, required_scope=Scope.RECORDS_READ
        )
        unique = list(dict.fromkeys(value for value in values if value))
        if not unique:
            return []
        return self._records.existing_values(
            workspace_id=col["workspace_id"],
            project_id=col["project_id"],
            collection_id=collection_id,
            field=key,
            values=unique,
        )

    def batch_create(
        self,
        actor: Actor,
        collection_id: str,
        items: list[dict[str, Any]],
        *,
        source_type: str = "api",
    ) -> dict[str, Any]:
        if len(items) > self._settings.max_batch_records:
            raise PayloadTooLargeError(
                f"Batch exceeds max {self._settings.max_batch_records} records"
            )
        col = self._collections.get_collection(
            actor, collection_id, required_scope=Scope.RECORDS_WRITE
        )
        ws_id = col["workspace_id"]
        proj_id = col["project_id"]
        schema_json = col.get("schema_json", {})

        results: list[dict[str, Any]] = []
        succeeded = 0
        failed = 0
        for idx, item in enumerate(items):
            try:
                _validate_against_collection_schema(schema_json, item)
                rec = self._records.insert_one(
                    workspace_id=ws_id,
                    project_id=proj_id,
                    collection_id=collection_id,
                    data=item,
                    created_by=actor.principal_id,
                    source={"type": source_type, "request_id": get_request_id()},
                )
                results.append(
                    {"index": idx, "status": "created", "id": rec["id"], "version": rec["version"]}
                )
                succeeded += 1
            except ValidationError as exc:
                results.append({"index": idx, "status": "error", "error": exc.message})
                failed += 1

        self._audit.record(
            tenant=ws_id,
            actor_id=actor.principal_id,
            action="record.batch_create",
            target=f"collection:{collection_id}",
            decision="allow",
            metadata={"succeeded": succeeded, "failed": failed},
        )
        return {"succeeded": succeeded, "failed": failed, "items": results}

    def get_record(self, actor: Actor, collection_id: str, record_id: str) -> dict[str, Any]:
        col = self._collections.get_collection(
            actor, collection_id, required_scope=Scope.RECORDS_READ
        )
        rec = self._records.get_by_id(
            workspace_id=col["workspace_id"],
            project_id=col["project_id"],
            collection_id=collection_id,
            record_id=record_id,
        )
        if rec is None:
            raise NotFoundError("Record not found")
        if isinstance(rec.get("data"), dict):
            rec["data"] = redact_data(col, rec["data"])
        return rec

    def update_record(
        self,
        actor: Actor,
        collection_id: str,
        record_id: str,
        patch: dict[str, Any],
        expected_version: int,
    ) -> dict[str, Any]:
        if any(k in _RESERVED_DATA_KEYS for k in patch):
            raise ValidationError("Cannot modify reserved metadata fields")
        col = self._collections.get_collection(
            actor, collection_id, required_scope=Scope.RECORDS_WRITE
        )
        ws_id = col["workspace_id"]
        proj_id = col["project_id"]

        current = self._records.get_by_id(
            workspace_id=ws_id,
            project_id=proj_id,
            collection_id=collection_id,
            record_id=record_id,
        )
        if current is None:
            raise NotFoundError("Record not found")

        merged = dict(current["data"])
        for k, v in patch.items():
            if v is None:
                merged.pop(k, None)
            else:
                merged[k] = v

        _validate_against_collection_schema(col.get("schema_json", {}), merged)
        updated = self._records.update_with_version(
            workspace_id=ws_id,
            project_id=proj_id,
            collection_id=collection_id,
            record_id=record_id,
            expected_version=expected_version,
            new_data=merged,
        )
        if updated is None:
            raise NotFoundError("Record not found")
        self._audit.record(
            tenant=ws_id,
            actor_id=actor.principal_id,
            action="record.update",
            target=f"record:{record_id}",
            decision="allow",
        )
        return updated

    def delete_record(
        self,
        actor: Actor,
        collection_id: str,
        record_id: str,
        expected_version: int,
    ) -> dict[str, Any]:
        col = self._collections.get_collection(
            actor, collection_id, required_scope=Scope.RECORDS_DELETE
        )
        ws_id = col["workspace_id"]
        deleted = self._records.soft_delete_with_version(
            workspace_id=ws_id,
            project_id=col["project_id"],
            collection_id=collection_id,
            record_id=record_id,
            expected_version=expected_version,
        )
        if deleted is None:
            raise NotFoundError("Record not found")
        self._audit.record(
            tenant=ws_id,
            actor_id=actor.principal_id,
            action="record.delete",
            target=f"record:{record_id}",
            decision="allow",
        )
        return deleted

    def restore_record(self, actor: Actor, collection_id: str, record_id: str) -> dict[str, Any]:
        col = self._collections.get_collection(
            actor, collection_id, required_scope=Scope.RECORDS_WRITE
        )
        ws_id = col["workspace_id"]
        restored = self._records.restore(
            workspace_id=ws_id,
            project_id=col["project_id"],
            collection_id=collection_id,
            record_id=record_id,
        )
        if restored is None:
            raise NotFoundError("Deleted record not found")
        self._audit.record(
            tenant=ws_id,
            actor_id=actor.principal_id,
            action="record.restore",
            target=f"record:{record_id}",
            decision="allow",
        )
        return restored

    def search_records(
        self,
        actor: Actor,
        collection_id: str,
        *,
        filter_ast: dict[str, Any] | None = None,
        text: str | None = None,
        sort: list[dict[str, str]] | None = None,
        fields: list[str] | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        max_result_bytes: int | None = None,
    ) -> dict[str, Any]:
        col = self._collections.get_collection(
            actor, collection_id, required_scope=Scope.RECORDS_READ
        )
        if text is not None:
            sort_public, direction = self._search_sort(col, sort)
            if filter_ast is not None or fields is not None or sort_public != "created_at":
                raise ValidationError("Text search uses creation date sort and full record values")
            return self._search_text(col, text, self._page_size(limit), direction, cursor)

        compact = actor.is_mcp and not fields
        prepared = self.prepare_structured_search(
            actor, col, filter_ast=filter_ast, sort=sort, fields=fields,
            limit=limit, cursor=cursor, compact=compact,
        )
        page_size = prepared.query.limit - 1
        sort_field_public = prepared.sort_field
        sig = prepared.signature
        try:
            rows = self._records.find_page(
                query=prepared.query,
                max_time_ms=prepared.max_time_ms,
                max_result_bytes=max_result_bytes,
            )
        except ExecutionTimeout as exc:
            raise ServiceUnavailableError(
                "Structured search exceeded the MongoDB time budget. "
                "Use a more selective filter or ask an administrator to inspect its query plan."
            ) from exc

        has_more = len(rows) > page_size
        page_rows = rows[:page_size]
        next_cursor = None
        if has_more and page_rows:
            last = page_rows[-1]
            if sort_field_public == "id":
                sort_val: Any = last["id"]
            elif sort_field_public in {"created_at", "updated_at"}:
                # serialize_doc turned the BSON Date into an ISO string; restore the
                # datetime so the keyset cursor compares Date-to-Date in MongoDB.
                sort_val = parse_iso_datetime(last.get(sort_field_public))
            elif sort_field_public == "version":
                sort_val = last.get(sort_field_public)
            else:
                sort_val = last.get(
                    "_dc_cursor_value", value_at(last.get("data", {}), sort_field_public)
                )
            next_cursor = encode_cursor(
                secret=self._settings.jwt_secret_key,
                sig=sig,
                sort_value=sort_val,
                last_id=last["id"],
            )

        for row in page_rows:
            row.pop("_dc_cursor_value", None)
            data = redact_data(col, row.get("data", {}))
            if compact:
                omissions = [
                    field for field in row.pop("omitted_fields", []) if field_readable(col, field)
                ]
                if omissions:
                    row["omitted_fields"] = omissions
            if "data" in row:
                row["data"] = data

        return {
            "items": page_rows,
            "next_cursor": next_cursor,
            "has_more": has_more,
            "limit": page_size,
        }

    def _page_size(self, limit: int | None) -> int:
        page_size = min(
            limit or self._settings.default_query_page_size,
            self._settings.structured_search_max_page_size,
            self._settings.max_query_page_size,
        )
        if page_size < 1:
            raise ValidationError("limit must be >= 1")
        return page_size

    @staticmethod
    def _search_sort(
        col: dict[str, Any], sort: list[dict[str, str]] | None
    ) -> tuple[str, str]:
        if not sort:
            return "created_at", "desc"
        first_sort = sort[0]
        field = first_sort.get("field", "created_at")
        direction = first_sort.get("direction", "desc").lower()
        if direction not in {"asc", "desc"}:
            raise ValidationError("sort direction must be 'asc' or 'desc'")
        allowed = filterable_fields_for_collection(col)
        if allowed is not None:
            allowed = allowed | set(col.get("sortable_fields") or [])
        validate_field_name(field, allowed)
        if mongo_field_name(field).startswith("data."):
            checked_path(col, field)
        return field, direction

    def prepare_structured_search(
        self,
        actor: Actor,
        col: dict[str, Any],
        *,
        filter_ast: dict[str, Any] | None = None,
        sort: list[dict[str, str]] | None = None,
        fields: list[str] | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        compact: bool = False,
    ) -> PreparedRecordSearch:
        sort_field, direction = self._search_sort(col, sort)
        physical_sort = mongo_field_name(sort_field)
        sort_direction = 1 if direction == "asc" else -1
        mongo_filter = compile_filter(
            filter_ast, allowed_fields=filterable_fields_for_collection(col)
        )
        for field, _, _ in iter_filter_predicates(filter_ast):
            if mongo_field_name(field).startswith("data."):
                checked_path(col, field)
        plan = plan_search(actor, col, filter_ast, sort, fields, settings=self._settings)
        if plan.mode == "rejected":
            raise QueryNotIndexedError(
                plan.refusal_reason or "Query is not backed by an approved source index"
            )
        for field in fields or ():
            checked_path(col, field)

        workspace_id, collection_id = col["workspace_id"], col["id"]
        sig = query_signature(workspace_id, collection_id, filter_ast, physical_sort, direction)
        cursor_filter = decode_cursor(
            cursor=cursor, secret=self._settings.jwt_secret_key, expected_sig=sig,
            sort_field=physical_sort, sort_direction=sort_direction,
        ) if cursor else None
        return PreparedRecordSearch(
            query=self._records.page_query(
                workspace_id=workspace_id, project_id=col["project_id"],
                collection_id=collection_id, mongo_filter=mongo_filter,
                sort_field=physical_sort, sort_direction=sort_direction,
                limit=self._page_size(limit) + 1, cursor_filter=cursor_filter,
                projection=compile_projection(fields), compact=compact,
            ),
            sort_field=sort_field, signature=sig,
            max_time_ms=min(
                self._settings.max_query_time_ms, self._settings.structured_search_max_time_ms
            ),
        )

    def _search_text(
        self,
        collection: dict[str, Any],
        text: str,
        page_size: int,
        direction: str,
        cursor: str | None,
    ) -> dict[str, Any]:
        text = text.strip()
        if not text or len(text) > _MAX_TEXT_QUERY_LENGTH:
            raise ValidationError(f"Enter 1–{_MAX_TEXT_QUERY_LENGTH} characters to search")

        workspace_id = collection["workspace_id"]
        project_id = collection["project_id"]
        collection_id = collection["id"]
        needle = _fold_text(text)
        signature = query_signature(
            workspace_id, collection_id, {"text": needle}, "created_at", direction
        )
        secret = self._settings.jwt_secret_key
        sort_dir = 1 if direction == "asc" else -1
        cursor_filter = (
            decode_cursor(
                cursor=cursor,
                secret=secret,
                expected_sig=signature,
                sort_field="created_at",
                sort_direction=sort_dir,
            )
            if cursor
            else None
        )
        timeout_ms = min(
            self._settings.structured_search_max_time_ms, self._settings.max_query_time_ms
        )
        if not self._text_scan_slots.acquire(blocking=False):
            raise ServiceUnavailableError("Text search is busy. Try again shortly.")

        # Read one extra record to distinguish an exhausted collection from a full page.
        items: list[dict[str, Any]] = []
        last_scanned: dict[str, Any] | None = None
        checked = 0
        has_more = False
        deadline = time.monotonic() + timeout_ms / 1000
        try:
            with self._records.scan_created_page(
                workspace_id=workspace_id,
                project_id=project_id,
                collection_id=collection_id,
                direction=sort_dir,
                limit=_TEXT_SCAN_BATCH_SIZE + 1,
                cursor_filter=cursor_filter,
                max_time_ms=timeout_ms,
            ) as records:
                for record in records:
                    if (
                        checked == _TEXT_SCAN_BATCH_SIZE
                        or len(items) == page_size
                        or (checked and time.monotonic() >= deadline)
                    ):
                        has_more = True
                        break
                    checked += 1
                    last_scanned = record
                    if _contains_text(record.get("data"), needle):
                        serialized = serialize_doc(record)
                        if serialized is not None:
                            items.append(serialized)
        except ExecutionTimeout as exc:
            raise ServiceUnavailableError("Text search timed out. Try again shortly.") from exc
        finally:
            self._text_scan_slots.release()

        next_cursor = None
        if has_more and last_scanned is not None:
            next_cursor = encode_cursor(
                secret=secret,
                sig=signature,
                sort_value=last_scanned["created_at"],
                last_id=str(last_scanned["_id"]),
            )
        return {
            "items": items,
            "has_more": has_more,
            "next_cursor": next_cursor,
            "limit": page_size,
            "scanned": checked,
        }

    def count_records(
        self,
        actor: Actor,
        collection_id: str,
        *,
        filter_ast: dict[str, Any] | None = None,
    ) -> int:
        col = self._collections.get_collection(
            actor, collection_id, required_scope=Scope.RECORDS_READ
        )
        allowed = filterable_fields_for_collection(col)
        mongo_filter = compile_filter(filter_ast, allowed_fields=allowed)
        return self._records.count(
            workspace_id=col["workspace_id"],
            project_id=col["project_id"],
            collection_id=collection_id,
            mongo_filter=mongo_filter,
            max_time_ms=self._settings.max_query_time_ms,
        )
