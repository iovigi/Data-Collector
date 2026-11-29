"""Saved, bounded ETL batches over existing collection and external adapters."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from functools import partial
from pathlib import Path
from typing import Any

from bson import ObjectId
from pydantic_core import to_jsonable_python
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from data_collector.config import Settings
from data_collector.domain.data_sources import (
    ConfiguredSource,
    LocalFileSource,
    MongoDBSource,
    SQLSource,
)
from data_collector.domain.entities import utc_now
from data_collector.domain.exceptions import (
    AuthorizationError,
    BatchRolledBackError,
    ConflictError,
    DomainError,
    NotFoundError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from data_collector.domain.identities import Actor, PrincipalType, Scope
from data_collector.domain.pipelines import PipelineDefinition, PipelineRunRequest, SchemaOperation
from data_collector.domain.policies import require_workspace_membership
from data_collector.infrastructure.job_queue import JobQueue
from data_collector.infrastructure.repositories.base import serialize_doc, to_object_id
from data_collector.infrastructure.repositories.record_repo import RecordRepository
from data_collector.infrastructure.repositories.tenant_repo import (
    JobRepository,
    WorkspaceRepository,
)
from data_collector.infrastructure.source_adapters import (
    MongoDBAdapter,
    SourceAdapter,
    SourcePage,
    _collect_page,
    build_source_adapter,
)
from data_collector.infrastructure.source_registry import SourceRegistry
from data_collector.infrastructure.sql_sources import insert_rows, schema_operation
from data_collector.services.audit_service import AuditService
from data_collector.services.collection_service import CollectionService
from data_collector.services.export_service import sanitize_csv_cell
from data_collector.services.query_dsl import decode_cursor_payload, encode_cursor, query_signature

_MAX_BYTES = 8 * 1024 * 1024
_READ_SECONDS = 45


class PipelineService:
    def __init__(
        self,
        *,
        db: Database[Any],
        settings: Settings,
        workspaces: WorkspaceRepository,
        collections: CollectionService,
        records: RecordRepository,
        jobs: JobRepository,
        audit: AuditService,
        adapters: Mapping[str, SourceAdapter] | None = None,
        registry: SourceRegistry | None = None,
    ) -> None:
        self._definitions = db.etl_pipelines
        self._claims = db.etl_batch_claims
        self._settings = settings
        self._registry = registry or SourceRegistry(settings)
        self._workspaces = workspaces
        self._collections = collections
        self._records = records
        self._jobs = jobs
        self._audit = audit
        self._adapters = dict(adapters or {})

    def _authorize(self, actor: Actor, workspace_id: str, scope: Scope) -> None:
        role = self._workspaces.get_membership_role(workspace_id, actor.principal_id)
        require_workspace_membership(actor, workspace_id, role, scope)
        if (
            actor.principal_type != PrincipalType.USER
            or actor.is_mcp
            or actor.allowed_collection_ids is not None
        ):
            raise AuthorizationError("This operation requires workspace-wide access")

    def _source(self, workspace_id: str, source_id: str) -> ConfiguredSource:
        source = self._registry.get(workspace_id, source_id)
        if source is None or source.workspace_id != workspace_id:
            raise NotFoundError("Source not found in this workspace")
        return source

    def _writable(self, source: ConfiguredSource) -> bool:
        return bool(
            (isinstance(source, SQLSource) and source.write_dsn_env)
            or (
                isinstance(source, MongoDBSource)
                and source.write_uri_env
                and source.database != self._settings.mongodb_db
            )
            or (isinstance(source, LocalFileSource) and source.writable and source.format == "csv")
        )

    def options(self, actor: Actor, workspace_id: str) -> list[dict[str, Any]]:
        self._authorize(actor, workspace_id, Scope.COLLECTION_MANAGE)
        return [
            {
                "id": source_id,
                "name": definition.name,
                "kind": definition.kind,
                "writable": self._writable(definition),
                "schema_changes": isinstance(definition, SQLSource)
                and definition.allow_schema_changes,
                "database_creation": (
                    isinstance(definition, SQLSource)
                    and bool(definition.provision_database)
                    and bool(definition.admin_dsn_env)
                ),
            }
            for source_id, definition in self._registry.entries(workspace_id).items()
            if definition.workspace_id == workspace_id
        ]

    def list_pipelines(self, actor: Actor, workspace_id: str) -> list[dict[str, Any]]:
        self._authorize(actor, workspace_id, Scope.COLLECTION_MANAGE)
        return [
            serialized
            for row in self._definitions.find({"workspace_id": workspace_id})
            .sort("_id", -1)
            .limit(100)
            if (serialized := serialize_doc(row)) is not None
        ]

    def _validate(
        self, workspace_id: str, definition: PipelineDefinition
    ) -> tuple[ConfiguredSource | None, ConfiguredSource]:
        source = self._source(workspace_id, definition.source_id) if definition.source_id else None
        target = self._source(workspace_id, definition.target_id)
        if not self._writable(target):
            raise AuthorizationError("The destination is not configured for writes")
        if isinstance(target, SQLSource) and target.key not in definition.fields:
            raise ValidationError("Map the destination key to an input field")
        if isinstance(target, MongoDBSource) and "_id" not in definition.fields:
            raise ValidationError("Map the MongoDB destination _id to an input field")
        if (
            isinstance(source, MongoDBSource)
            and isinstance(target, MongoDBSource)
            and source.database == target.database
            and source.collection == target.collection
            and source.uri_env in (target.uri_env, target.write_uri_env)
        ):
            raise ValidationError("Use a distinct input and destination MongoDB collection")
        if (
            isinstance(source, SQLSource)
            and isinstance(target, SQLSource)
            and source.kind == target.kind
            and source.db_schema == target.db_schema
            and source.table == target.table
            and source.dsn_env in (target.dsn_env, target.write_dsn_env)
        ):
            raise ValidationError("Use a distinct input and destination SQL table")
        if (
            isinstance(source, LocalFileSource)
            and isinstance(target, LocalFileSource)
            and Path(source.path) == Path(target.path)
        ):
            raise ValidationError("Use separate input and destination files")
        return source, target

    def create(
        self, actor: Actor, workspace_id: str, definition: PipelineDefinition
    ) -> dict[str, Any]:
        self._authorize(actor, workspace_id, Scope.COLLECTION_MANAGE)
        self._validate(workspace_id, definition)
        self._collection_seed(actor, workspace_id, definition)
        row = {
            "workspace_id": workspace_id,
            "definition": definition.model_dump(),
            "created_at": utc_now(),
        }
        row["_id"] = self._definitions.insert_one(row).inserted_id
        result = serialize_doc(row)
        assert result is not None
        return result

    def _collection_seed(
        self, actor: Actor, workspace_id: str, definition: PipelineDefinition
    ) -> dict[str, Any] | None:
        if not definition.collection_id:
            return None
        col = self._collections.get_collection(actor, definition.collection_id, Scope.RECORDS_READ)
        if col["workspace_id"] != workspace_id:
            raise NotFoundError("Input collection not found in this workspace")
        return col

    def _signature(
        self,
        workspace_id: str,
        pipeline_id: str,
        definition: PipelineDefinition,
        source: ConfiguredSource | None,
        target: ConfiguredSource,
    ) -> str:
        return query_signature(
            workspace_id,
            pipeline_id,
            {
                "pipeline": definition.model_dump(mode="json"),
                "input": source.model_dump(mode="json") if source else None,
                "output": target.model_dump(mode="json"),
                "file_root": self._settings.collection_source_file_root,
            },
            "pipeline",
            "asc",
        )

    def _verify_checkpoint(self, pipeline: dict[str, Any], cursor: str | None) -> None:
        previous = pipeline.get("last_applied_job_id")
        if previous is None:
            if cursor is not None:
                raise ConflictError("Start at the first batch")
            return
        job = self._jobs.get_by_id(previous)
        next_cursor = (job.get("output_ref") or {}).get("next_cursor") if job else None
        if next_cursor is None:
            raise ConflictError("This pipeline reached the end of its input")
        if cursor != next_cursor:
            raise ConflictError("Reload the pipeline and use its latest continuation")

    def submit(
        self,
        actor: Actor,
        workspace_id: str,
        pipeline_id: str,
        request: PipelineRunRequest,
        queue: JobQueue | None,
    ) -> dict[str, Any]:
        self._authorize(actor, workspace_id, Scope.COLLECTION_MANAGE)
        self._authorize(actor, workspace_id, Scope.JOBS_CREATE)
        self._authorize(actor, workspace_id, Scope.RECORDS_READ)
        pipeline = self._definitions.find_one(
            {
                "_id": to_object_id(pipeline_id, "pipeline_id"),
                "workspace_id": workspace_id,
            }
        )
        if pipeline is None:
            raise NotFoundError("Pipeline not found")
        self._verify_checkpoint(pipeline, request.cursor)
        definition = PipelineDefinition.model_validate(pipeline["definition"])
        seed = self._collection_seed(actor, workspace_id, definition)
        source, target = self._validate(workspace_id, definition)
        signature = self._signature(workspace_id, pipeline_id, definition, source, target)
        if request.cursor:
            decode_cursor_payload(
                cursor=request.cursor, secret=self._settings.jwt_secret_key, expected_sig=signature
            )
        job = self._jobs.create(
            workspace_id=workspace_id,
            initiator_id=actor.principal_id,
            job_type="etl",
            params={
                "pipeline_id": pipeline_id,
                "name": definition.name,
                "dry_run": request.dry_run,
                "signature": signature,
                "cursor": request.cursor,
                "collection_id": seed["id"] if seed else None,
            },
        )
        self._definitions.update_one(
            {"_id": pipeline["_id"], "workspace_id": workspace_id},
            {"$set": {"last_job_id": job["id"]}},
        )
        if queue:
            queue.enqueue("data_collector.workers.jobs.run_pipeline_job", job["id"])
            return self._jobs.get_by_id(job["id"]) or job
        return self.execute(job["id"])

    def _read_stored(self, col: dict[str, Any], position: Any, limit: int) -> SourcePage:
        with self._records.stream_active_by_id(
            workspace_id=col["workspace_id"],
            project_id=col["project_id"],
            collection_id=col["id"],
            after=ObjectId(position) if position is not None else None,
            limit=limit + 1,
        ) as cursor:

            def extract_rows() -> Iterator[dict[str, Any]]:
                for raw in cursor:
                    yield {**raw["data"], "@id": str(raw["_id"]), "@created_at": raw["created_at"]}

            return _collect_page(extract_rows(), limit, lambda row, _: row["@id"])

    def _reader(self, source: ConfiguredSource, source_id: str) -> SourceAdapter:
        return self._adapters.get(source_id) or build_source_adapter(
            source,
            file_root=self._settings.collection_source_file_root,
            max_file_bytes=self._settings.collection_source_max_file_bytes,
        )

    def _write_csv(
        self,
        source: LocalFileSource,
        columns: list[str],
        rows: list[tuple[Any, ...]],
        job_id: str,
    ) -> str:
        root_value = self._settings.collection_source_file_root
        if not root_value or not Path(root_value).is_absolute() or Path(source.path).is_absolute():
            raise ValidationError("Configure an absolute file root and a relative CSV destination")
        root = Path(root_value).resolve(strict=True)
        relative = Path(source.path)
        parent = (root / relative.parent).resolve(strict=True)
        if not parent.is_relative_to(root) or relative.suffix.lower() != ".csv":
            raise ValidationError("The CSV destination must be inside the configured file root")
        path = parent / f"{relative.stem}-{job_id}.csv"
        pending: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=parent, mode="w", encoding="utf-8", newline="", delete=False
            ) as handle:
                pending = Path(handle.name)
                writer = csv.writer(handle)
                writer.writerow([sanitize_csv_cell(column) for column in columns])
                for row in rows:
                    writer.writerow([sanitize_csv_cell(value) for value in row])
                handle.flush()
                os.fsync(handle.fileno())
            os.link(pending, path)
        except FileExistsError as exc:
            raise ConflictError("The CSV destination already exists. Use a new file.") from exc
        except OSError as exc:
            raise ServiceUnavailableError("Could not publish the new CSV destination") from exc
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)
        return path.name

    def _extract(
        self,
        definition: PipelineDefinition,
        reader: Callable[..., SourcePage],
        target: ConfiguredSource,
        position: Any,
    ) -> tuple[list[tuple[Any, ...]], Any]:
        rows: list[tuple[Any, ...]] = []
        size = 0
        deadline = time.monotonic() + _READ_SECONDS
        while len(rows) < definition.batch_size:
            if time.monotonic() >= deadline:
                raise ServiceUnavailableError("Batch read timed out. Try a smaller batch size.")
            page = reader(position=position, limit=min(50, definition.batch_size - len(rows)))
            for raw in page.rows:
                try:
                    values = tuple(raw[field] for field in definition.fields.values())
                except KeyError as exc:
                    raise ValidationError(f"Input field is missing: {exc.args[0]}") from exc
                safe = to_jsonable_python(
                    values, bytes_mode="base64", inf_nan_mode="null", fallback=str
                )
                encoded = json.dumps(safe, ensure_ascii=False)
                size += len(encoded.encode("utf-8"))
                if size > _MAX_BYTES:
                    raise PayloadTooLargeError("The batch is too large. Try a smaller batch size.")
                if isinstance(target, SQLSource):
                    safe = [
                        json.dumps(value, ensure_ascii=False)
                        if isinstance(value, (dict, list))
                        else value
                        for value in safe
                    ]
                rows.append(tuple(safe))
            if page.next_position is not None and (not page.rows or page.next_position == position):
                raise ValidationError("The input adapter failed to advance")
            position = page.next_position
            if position is None:
                break
        return rows, position

    def execute(self, job_id: str) -> dict[str, Any]:
        job = self._jobs.update_state(
            job_id,
            "running",
            started_at=utc_now(),
            expected_state="queued",
            expected_type="etl",
        )
        if job is None:
            existing = self._jobs.get_by_id(job_id)
            if existing is None:
                raise NotFoundError("Job not found")
            return existing

        try:
            output, count = self._execute_claimed(job)
        except DomainError as exc:
            result = self._jobs.update_state(
                job_id,
                "failed",
                error_summary=exc.message,
                finished_at=utc_now(),
            )
        except Exception:
            result = self._jobs.update_state(
                job_id,
                "failed",
                error_summary="ETL batch failed. Check the source and destination.",
                finished_at=utc_now(),
            )
        else:
            result = self._jobs.update_state(
                job_id,
                "completed",
                output_ref=output,
                finished_at=utc_now(),
                progress={"processed": count, "succeeded": count, "failed": 0, "total": count},
            )
            if not job["params"]["dry_run"] and result is not None:
                self._definitions.update_one(
                    {
                        "_id": to_object_id(job["params"]["pipeline_id"], "pipeline_id"),
                        "workspace_id": job["workspace_id"],
                    },
                    {"$set": {"last_applied_job_id": job_id}},
                )
        return result or job

    def _execute_claimed(self, job: dict[str, Any]) -> tuple[dict[str, Any], int]:
        params = job["params"]
        workspace_id = job["workspace_id"]
        pipeline_id = params["pipeline_id"]
        pipeline = self._definitions.find_one(
            {
                "_id": to_object_id(pipeline_id, "pipeline_id"),
                "workspace_id": workspace_id,
            }
        )
        if pipeline is None:
            raise NotFoundError("Pipeline not found")
        self._verify_checkpoint(pipeline, params["cursor"])
        definition = PipelineDefinition.model_validate(pipeline["definition"])
        # Recheck the initiator's workspace permissions before a queued job touches its target.
        actor = Actor(principal_id=job["initiator_id"], principal_type=PrincipalType.USER)
        self._authorize(actor, workspace_id, Scope.COLLECTION_MANAGE)
        self._authorize(actor, workspace_id, Scope.JOBS_CREATE)
        seed = self._collection_seed(actor, workspace_id, definition)
        source, target = self._validate(workspace_id, definition)
        signature = self._signature(workspace_id, pipeline_id, definition, source, target)
        if signature != params["signature"]:
            raise ConflictError("Source configuration changed. Submit a new run.")
        secret = self._settings.jwt_secret_key
        position = (
            decode_cursor_payload(cursor=params["cursor"], secret=secret, expected_sig=signature)[
                "v"
            ]
            if params["cursor"]
            else None
        )
        if source and definition.source_id:
            reader = self._reader(source, definition.source_id).read_page
        elif seed:
            reader = partial(self._read_stored, seed)
        else:
            raise NotFoundError("Pipeline input not found")
        if source and definition.source_id:
            with self._registry.activate(workspace_id, definition.source_id, source):
                rows, next_position = self._extract(definition, reader, target, position)
        else:
            rows, next_position = self._extract(definition, reader, target, position)
        next_cursor = (
            encode_cursor(secret=secret, sig=signature, sort_value=next_position, last_id="")
            if next_position is not None
            else None
        )
        if next_cursor and len(next_cursor) > 4096:
            raise ValidationError("The continuation key is too large")
        csv_name = None
        if rows and not params["dry_run"]:
            # A durable claim prevents two jobs from applying the same pipeline batch.
            batch = json.dumps([workspace_id, pipeline_id, position], sort_keys=True)
            claim_id = hashlib.sha256(batch.encode()).hexdigest()
            try:
                self._claims.insert_one(
                    {
                        "_id": claim_id,
                        "workspace_id": workspace_id,
                        "job_id": job["id"],
                        "claimed_at": utc_now(),
                    }
                )
            except DuplicateKeyError as exc:
                raise ConflictError(
                    "This batch was already claimed. Check its job before retrying."
                ) from exc
            try:
                with self._registry.activate(workspace_id, definition.target_id, target):
                    if isinstance(target, SQLSource):
                        insert_rows(target, list(definition.fields), rows)
                    elif isinstance(target, MongoDBSource):
                        MongoDBAdapter(target).insert_rows(list(definition.fields), rows)
                    elif isinstance(target, LocalFileSource):
                        csv_name = self._write_csv(target, list(definition.fields), rows, job["id"])
            except (BatchRolledBackError, ValidationError):
                self._claims.delete_one({"_id": claim_id, "job_id": job["id"]})
                raise
        return {
            "next_cursor": next_cursor,
            "dry_run": params["dry_run"],
            "file_name": csv_name,
        }, len(rows)

    def schema(
        self, actor: Actor, workspace_id: str, source_id: str, request: SchemaOperation
    ) -> dict[str, Any]:
        self._authorize(actor, workspace_id, Scope.COLLECTION_MANAGE)
        source = self._source(workspace_id, source_id)
        if not isinstance(source, SQLSource):
            raise ValidationError("Schema operations require a SQL source")
        if request.apply:
            self._authorize(actor, workspace_id, Scope.JOBS_CREATE)
        with self._registry.activate(workspace_id, source_id, source):
            statement = schema_operation(source, request)
        if request.apply:
            self._audit.record(
                tenant=workspace_id,
                actor_id=actor.principal_id,
                action=f"source.{request.operation}",
                target=f"source:{source_id}",
                decision="allow",
            )
        return {"statement": statement, "applied": request.apply}
