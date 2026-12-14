"""Tenant-isolated Records repository.

Every operation unconditionally injects workspace_id, project_id, and collection_id.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import Any

from bson import BSON, ObjectId
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.collection import Collection
from pymongo.cursor import Cursor
from pymongo.database import Database

from data_collector.domain.entities import utc_now
from data_collector.domain.exceptions import ConflictError, PayloadTooLargeError
from data_collector.domain.record_fields import compact_data
from data_collector.infrastructure.compact_records import compact_stage
from data_collector.infrastructure.repositories.base import serialize_doc, to_object_id


@dataclass(frozen=True)
class RecordPageQuery:
    filter: dict[str, Any]
    sort: list[tuple[str, int]]
    limit: int
    projection: dict[str, int] | None = None
    compact: bool = False

    def pipeline(self) -> list[dict[str, Any]] | None:
        sort_field = self.sort[0][0]
        stages: list[dict[str, Any]] = [
            {"$match": self.filter}, {"$sort": dict(self.sort)}, {"$limit": self.limit},
        ]
        if self.compact:
            return [
                *stages,
                compact_stage("$" + sort_field if sort_field.startswith("data.") else None),
            ]
        if self.projection and sort_field.startswith("data.") and not any(
            sort_field == path or sort_field.startswith(path + ".") for path in self.projection
        ):
            # Keep the original API projection while retaining the actual value for keyset paging.
            return [
                *stages,
                {"$set": {"_dc_cursor_value": "$" + sort_field}},
                {"$project": {**self.projection, "_dc_cursor_value": 1}},
            ]
        return None

    def command(self, collection_name: str, max_time_ms: int) -> dict[str, Any]:
        pipeline = self.pipeline()
        if pipeline is not None:
            return {
                "aggregate": collection_name, "pipeline": pipeline, "cursor": {},
                "maxTimeMS": max_time_ms, "allowDiskUse": False,
            }
        command: dict[str, Any] = {
            "find": collection_name, "filter": self.filter, "sort": dict(self.sort),
            "limit": self.limit, "maxTimeMS": max_time_ms, "allowDiskUse": False,
        }
        if self.projection is not None:
            command["projection"] = self.projection
        return command


class RecordRepository:
    """Repository over the shared `records` collection with strict tenant scope."""

    def __init__(self, db: Database[Any]) -> None:
        self._col = db.records

    @staticmethod
    def _scope(workspace_id: str, project_id: str, collection_id: str) -> dict[str, Any]:
        return {
            "workspace_id": workspace_id,
            "project_id": project_id,
            "collection_id": collection_id,
        }

    def existing_values(
        self,
        *,
        workspace_id: str,
        project_id: str,
        collection_id: str,
        field: str,
        values: list[str],
        max_time_ms: int = 5000,
    ) -> list[str]:
        """Which of `values` an active record holds at data.<field>."""
        path = f"data.{field}"
        query = {
            **self._scope(workspace_id, project_id, collection_id),
            "deleted_at": None,
            path: {"$in": values},
        }
        cur = self._col.find(query, {path: 1})
        with contextlib.suppress(TypeError, NotImplementedError):
            cur = cur.max_time_ms(max_time_ms)
        found: set[str] = set()
        with contextlib.closing(cur):
            for row in cur:
                value: Any = row.get("data") or {}
                for segment in field.split("."):
                    value = value.get(segment) if isinstance(value, dict) else None
                if isinstance(value, str):
                    found.add(value)
        return [value for value in values if value in found]

    def insert_one(
        self,
        *,
        workspace_id: str,
        project_id: str,
        collection_id: str,
        data: dict[str, Any],
        created_by: str,
        source: dict[str, Any],
    ) -> dict[str, Any]:
        now = utc_now()
        doc = {
            **self._scope(workspace_id, project_id, collection_id),
            "data": data,
            "version": 1,
            "created_at": now,
            "updated_at": now,
            "created_by": created_by,
            "deleted_at": None,
            "source": source,
        }
        res = self._col.insert_one(doc)
        doc["_id"] = res.inserted_id
        return serialize_doc(doc)  # type: ignore[return-value]

    def get_by_id(
        self,
        *,
        workspace_id: str,
        project_id: str,
        collection_id: str,
        record_id: str,
        include_deleted: bool = False,
    ) -> dict[str, Any] | None:
        query: dict[str, Any] = {
            **self._scope(workspace_id, project_id, collection_id),
            "_id": to_object_id(record_id, "record_id"),
        }
        if not include_deleted:
            query["deleted_at"] = None
        return serialize_doc(self._col.find_one(query))

    def update_with_version(
        self,
        *,
        workspace_id: str,
        project_id: str,
        collection_id: str,
        record_id: str,
        expected_version: int,
        new_data: dict[str, Any],
    ) -> dict[str, Any] | None:
        oid = to_object_id(record_id, "record_id")
        scope = {
            **self._scope(workspace_id, project_id, collection_id),
            "_id": oid,
            "deleted_at": None,
        }
        doc = self._col.find_one_and_update(
            {**scope, "version": expected_version},
            {
                "$set": {"data": new_data, "updated_at": utc_now()},
                "$inc": {"version": 1},
            },
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            existing = self._col.find_one(scope, {"version": 1})
            if existing is not None:
                raise ConflictError(
                    f"Version conflict: expected {expected_version}, "
                    f"current {existing.get('version')}"
                )
            return None
        return serialize_doc(doc)

    def soft_delete_with_version(
        self,
        *,
        workspace_id: str,
        project_id: str,
        collection_id: str,
        record_id: str,
        expected_version: int,
    ) -> dict[str, Any] | None:
        oid = to_object_id(record_id, "record_id")
        scope = {
            **self._scope(workspace_id, project_id, collection_id),
            "_id": oid,
            "deleted_at": None,
        }
        doc = self._col.find_one_and_update(
            {**scope, "version": expected_version},
            {
                "$set": {"deleted_at": utc_now(), "updated_at": utc_now()},
                "$inc": {"version": 1},
            },
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            existing = self._col.find_one(scope, {"version": 1})
            if existing is not None:
                raise ConflictError(
                    f"Version conflict: expected {expected_version}, "
                    f"current {existing.get('version')}"
                )
            return None
        return serialize_doc(doc)

    def restore(
        self,
        *,
        workspace_id: str,
        project_id: str,
        collection_id: str,
        record_id: str,
    ) -> dict[str, Any] | None:
        oid = to_object_id(record_id, "record_id")
        doc = self._col.find_one_and_update(
            {
                **self._scope(workspace_id, project_id, collection_id),
                "_id": oid,
                "deleted_at": {"$ne": None},
            },
            {
                "$set": {"deleted_at": None, "updated_at": utc_now()},
                "$inc": {"version": 1},
            },
            return_document=ReturnDocument.AFTER,
        )
        return serialize_doc(doc)

    @classmethod
    def page_query(
        cls,
        *,
        workspace_id: str,
        project_id: str,
        collection_id: str,
        mongo_filter: dict[str, Any],
        sort_field: str,
        sort_direction: int,
        limit: int,
        cursor_filter: dict[str, Any] | None = None,
        projection: dict[str, int] | None = None,
        compact: bool = False,
    ) -> RecordPageQuery:
        query = {**cls._scope(workspace_id, project_id, collection_id), "deleted_at": None}
        # Keep the tenant and active-record equalities explicit for partial-index eligibility.
        if predicates := [part for part in (mongo_filter, cursor_filter) if part]:
            query["$and"] = predicates

        sort_dir = ASCENDING if sort_direction >= 0 else DESCENDING
        sort_spec = [(sort_field, sort_dir), ("_id", sort_dir)]
        if sort_field == "_id":
            sort_spec = [("_id", sort_dir)]

        return RecordPageQuery(query, sort_spec, limit, projection, compact)

    def find_page(
        self,
        *,
        query: RecordPageQuery,
        max_time_ms: int = 5000,
        max_result_bytes: int | None = None,
    ) -> list[dict[str, Any]]:
        # The in-memory test adapter cannot evaluate the BSON compaction expression.
        pipeline = (
            query.pipeline() if not query.compact or isinstance(self._col, Collection) else None
        )
        if pipeline is not None:
            rows = self._col.aggregate(pipeline, maxTimeMS=max_time_ms)
            return self._serialize_page(rows, max_result_bytes, compact=query.compact)
        cursor = self._col.find(query.filter, query.projection).sort(query.sort).limit(query.limit)
        with contextlib.suppress(TypeError, NotImplementedError):
            cursor = cursor.max_time_ms(max_time_ms)
        return self._serialize_page(cursor, max_result_bytes, compact=query.compact)

    @staticmethod
    def _serialize_page(rows: Any, max_bytes: int | None, *, compact: bool) -> list[dict[str, Any]]:
        output = []
        size = 0
        with contextlib.closing(rows):
            for row in rows:
                if compact:
                    row["data"], omitted = compact_data(row.get("data") or {})
                    if omitted:
                        row["omitted_fields"] = sorted(
                            set(row.get("omitted_fields", [])) | set(omitted)
                        )
                if max_bytes is not None:
                    size += len(BSON.encode(row))
                    if size > max_bytes:
                        raise PayloadTooLargeError(
                            "Record page exceeds the byte budget. Use a smaller limit or "
                            "read individual records and attachments."
                        )
                result = serialize_doc(row)
                if result is not None:
                    output.append(result)
        return output

    def stream_active_by_id(
        self,
        *,
        workspace_id: str,
        project_id: str,
        collection_id: str,
        after: ObjectId | None,
        limit: int,
    ) -> Cursor[dict[str, Any]]:
        query: dict[str, Any] = {
            **self._scope(workspace_id, project_id, collection_id),
            "deleted_at": None,
        }
        if after is not None:
            query["_id"] = {"$gt": after}
        return (
            self._col.find(query)
            .hint(
                [
                    ("workspace_id", ASCENDING),
                    ("project_id", ASCENDING),
                    ("collection_id", ASCENDING),
                    ("deleted_at", ASCENDING),
                    ("_id", ASCENDING),
                ]
            )
            .sort("_id", ASCENDING)
            .limit(limit)
            .batch_size(1)
            .max_time_ms(5000)
        )

    def scan_created_page(
        self,
        *,
        workspace_id: str,
        project_id: str,
        collection_id: str,
        direction: int,
        limit: int,
        cursor_filter: dict[str, Any] | None,
        max_time_ms: int,
    ) -> Cursor[dict[str, Any]]:
        query = {
            **self._scope(workspace_id, project_id, collection_id),
            "deleted_at": None,
            **(cursor_filter or {}),
        }
        return (
            self._col.find(query)
            .hint(
                [
                    ("workspace_id", ASCENDING),
                    ("project_id", ASCENDING),
                    ("collection_id", ASCENDING),
                    ("deleted_at", ASCENDING),
                    ("created_at", DESCENDING),
                    ("_id", DESCENDING),
                ]
            )
            .sort([("created_at", direction), ("_id", direction)])
            .limit(limit)
            .batch_size(16)
            .max_time_ms(max_time_ms)
        )

    def count(
        self,
        *,
        workspace_id: str,
        project_id: str,
        collection_id: str,
        mongo_filter: dict[str, Any],
        max_time_ms: int = 5000,
    ) -> int:
        query: dict[str, Any] = {
            **self._scope(workspace_id, project_id, collection_id),
            "deleted_at": None,
        }
        if mongo_filter:
            query = {"$and": [query, mongo_filter]}
        try:
            return int(self._col.count_documents(query, maxTimeMS=max_time_ms))
        except TypeError:
            return int(self._col.count_documents(query))

    def count_for_collection(self, *, workspace_id: str, collection_id: str) -> dict[str, int]:
        """Active and trashed (soft-deleted) record counts for one collection."""
        scope = {"workspace_id": workspace_id, "collection_id": collection_id}
        active = int(self._col.count_documents({**scope, "deleted_at": None}))
        trashed = int(self._col.count_documents({**scope, "deleted_at": {"$ne": None}}))
        return {"active": active, "trashed": trashed, "total": active + trashed}

    def delete_all_for_collection(self, *, workspace_id: str, collection_id: str) -> int:
        """Hard-delete every record (active and trashed) of one collection in a single
        deleteMany. Scoped by workspace_id AND collection_id; never call without both."""
        if not workspace_id or not collection_id:
            raise ValueError("workspace_id and collection_id are required")
        res = self._col.delete_many({"workspace_id": workspace_id, "collection_id": collection_id})
        return int(res.deleted_count)
