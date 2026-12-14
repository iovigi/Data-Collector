"""On-demand MongoDB index management for logical collections in shared records."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4

import pymongo
from pydantic import BaseModel, ConfigDict, Field
from pymongo.database import Database
from pymongo.errors import PyMongoError
from redis.exceptions import RedisError

from data_collector.config import Settings
from data_collector.domain.exceptions import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationError,
)
from data_collector.domain.identities import Actor, Scope
from data_collector.domain.record_fields import checked_path, field_readable
from data_collector.infrastructure.crypto import sign_intent_token, verify_intent_token
from data_collector.infrastructure.repositories.tenant_repo import DeleteIntentRepository
from data_collector.services.audit_service import AuditService
from data_collector.services.collection_service import CollectionService
from data_collector.services.query_dsl import mongo_field_name, validate_field_name
from data_collector.services.record_service import (
    PreparedRecordSearch,
    RecordService,
    filterable_fields_for_collection,
)

_INTENT_SECONDS = 300
_MANAGED_NAME = re.compile(r"dcix_[a-zA-Z0-9_-]{1,48}_[0-9a-f]{32}")
_SHARED_KEYS = {
    (("_id", 1),),
    (("workspace_id", 1), ("deleted_at", 1)),
    (
        ("workspace_id", 1), ("project_id", 1), ("collection_id", 1), ("deleted_at", 1),
        ("_id", 1),
    ),
    (
        ("workspace_id", 1), ("project_id", 1), ("collection_id", 1), ("deleted_at", 1),
        ("created_at", -1), ("_id", -1),
    ),
}
_SOURCE_KEY = (("workspace_id", 1), ("collection_id", 1), ("data.dc_event.source_key", 1))
_PLAN_METRICS = ("executionTimeMillis", "totalDocsExamined", "totalKeysExamined", "nReturned")


class RecordIndexKey(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: str = Field(min_length=1, max_length=128)
    direction: Literal["asc", "desc"]


class IndexCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    keys: list[RecordIndexKey] = Field(min_length=1, max_length=8)
    name: str = Field(default="records", pattern=r"^[a-zA-Z0-9_-]{1,48}$")
    dry_run: bool = True
    confirmation_token: str | None = Field(default=None, max_length=4096)


class IndexDrop(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=150)
    dry_run: bool = True
    confirm_name: str | None = Field(default=None, max_length=150)
    confirmation_token: str | None = Field(default=None, max_length=4096)


def _active_scope(collection: dict[str, Any]) -> dict[str, Any]:
    return {
        "workspace_id": collection["workspace_id"], "project_id": collection["project_id"],
        "collection_id": collection["id"], "deleted_at": None,
    }


def _index_keys(index: dict[str, Any]) -> list[tuple[str, Any]]:
    return list(index["key"].items())


def _shared(collection: dict[str, Any], index: dict[str, Any]) -> bool:
    keys = tuple(_index_keys(index))
    partial = index.get("partialFilterExpression")
    if partial is not None:
        return keys == _SOURCE_KEY and partial == {"data.dc_event.source_key": {"$exists": True}}
    if keys in _SHARED_KEYS:
        return True
    declared = (filterable_fields_for_collection(collection) or set()) | set(
        collection.get("sortable_fields") or []
    )
    metadata = {*_active_scope(collection), "_id", "created_at", "updated_at", "version"}
    return all(
        field in metadata or field.startswith("data.") and (
            field[5:] in declared or field[5:].split(".", 1)[0] in declared
        ) and field_readable(collection, field[5:])
        for field, _ in keys
    )


def _safe_plan(root: Any, visible_names: set[str]) -> list[dict[str, Any]]:
    """Extract stages only. MongoDB plans can contain actual filter values and shard names."""
    stages: list[dict[str, Any]] = []

    def walk(node: Any, depth: int) -> None:
        if depth > 24 or len(stages) >= 96 or not isinstance(node, dict):
            return
        if stage := node.get("stage"):
            index = node.get("indexName")
            entry: dict[str, Any] = {"stage": stage, "depth": depth}
            if index in visible_names:
                entry["indexName"] = index
            stages.append(entry)
            depth += 1
        for key in ("queryPlan", "winningPlan", "inputStage", "outerStage", "innerStage",
                    "thenStage", "elseStage", "child", "leftChild", "rightChild"):
            walk(node.get(key), depth)
        for key in ("inputStages", "shards", "children"):
            for child in node.get(key) or []:
                walk(child, depth)

    walk(root, 0)
    return stages


@contextlib.contextmanager
def _mongo_errors() -> Iterator[None]:
    try:
        yield
    except PyMongoError as exc:
        code = getattr(exc, "code", None)
        if exc.timeout or code == 50:
            message = (
                "MongoDB exceeded the operation time budget. "
                "Check the index catalog before retrying."
            )
        elif code in {13, 18}:
            message = "The Data Collector MongoDB account lacks privileges for this operation."
        elif code in {85, 86, 12586, 12587}:
            raise ConflictError("MongoDB reports a conflicting index definition or build") from None
        elif code == 171:
            raise ValidationError("This compound index includes parallel array fields") from None
        else:
            message = "MongoDB could not complete the index operation."
        raise ServiceUnavailableError(message) from None


class RecordIndexService:
    def __init__(
        self, settings: Settings, db: Database[Any], redis: Any,
        collections: CollectionService, records: RecordService,
        audit: AuditService, intents: DeleteIntentRepository,
    ) -> None:
        self.settings = settings
        self.db = db
        self.records = db.records
        self.redis = redis
        self.collections = collections
        self.search = records
        self.audit = audit
        self.intents = intents
        self.lock_prefix = f"dc:record-indexes:{db.name}"

    def _catalog(self) -> list[dict[str, Any]]:
        with _mongo_errors(), pymongo.timeout(5):
            return [dict(index) for index in self.records.list_indexes()]

    def _visible(
        self, col: dict[str, Any], catalog: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        scope = _active_scope(col)
        return [i for i in catalog if _shared(col, i) or i.get("partialFilterExpression") == scope]

    def _can_drop(self, col: dict[str, Any], index: dict[str, Any]) -> bool:
        return bool(
            _MANAGED_NAME.fullmatch(index["name"])
            and index.get("partialFilterExpression") == _active_scope(col)
            and not index.get("unique")
            and not index.get("sparse")
            and not index.get("hidden")
            and "expireAfterSeconds" not in index
            and all(type(order) is int and order in (-1, 1) for _, order in _index_keys(index))
        )

    def _describe(self, col: dict[str, Any], index: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": index["name"],
            "keys": [{"field": k, "direction": d} for k, d in _index_keys(index)],
            "scope": "shared" if _shared(col, index) else "active_collection",
            "partial_filter": index.get("partialFilterExpression"),
            "unique": bool(index.get("unique")),
            "hidden": bool(index.get("hidden")),
            "sparse": bool(index.get("sparse")),
            "can_drop": self._can_drop(col, index),
        }

    def list_indexes(self, actor: Actor, cid: str) -> dict[str, Any]:
        col = self.collections.get_collection(actor, cid, Scope.INDEXES_READ)
        catalog = self._catalog()
        visible = self._visible(col, catalog)
        return {
            "physical_collection": self.records.name,
            "shared_physical_collection": True,
            "items": [self._describe(col, index) for index in visible],
        }

    def index_stats(self, actor: Actor, cid: str) -> dict[str, Any]:
        col = self.collections.get_collection(actor, cid, Scope.INDEXES_READ)
        catalog = self._visible(col, self._catalog())
        scoped = [i["name"] for i in catalog if not _shared(col, i)]
        sizes: dict[str, int] = {}
        usage: dict[str, list[dict[str, Any]]] = {}
        unavailable = []
        timeout = self.settings.index_explain_max_time_ms
        if scoped:
            try:
                # A sharded collection can return one storageStats result per shard.
                with pymongo.timeout(timeout / 1000), self.records.aggregate(
                    [{"$collStats": {"storageStats": {}}}], maxTimeMS=timeout,
                ) as cursor:
                    for row in cursor:
                        for name, size in row["storageStats"].get("indexSizes", {}).items():
                            if name in scoped:
                                sizes[name] = sizes.get(name, 0) + size
            except PyMongoError:
                sizes.clear()
                unavailable.append("size_bytes")
            try:
                with pymongo.timeout(timeout / 1000), self.records.aggregate(
                    [{"$indexStats": {}}, {"$match": {"name": {"$in": scoped}}}],
                    maxTimeMS=timeout,
                ) as cursor:
                    for row in cursor:
                        accesses = row.get("accesses", {})
                        since = accesses.get("since")
                        usage.setdefault(row["name"], []).append({
                            "ops": accesses.get("ops"),
                            "since": since.isoformat() if isinstance(since, datetime) else None,
                        })
            except PyMongoError:
                usage.clear()
                unavailable.append("usage")
        return {
            "physical_collection": self.records.name,
            "unavailable_metrics": unavailable,
            "items": [{
                **self._describe(col, index),
                "size_bytes": sizes.get(index["name"]),
                "usage": usage.get(index["name"]),
            } for index in catalog],
        }

    @contextlib.contextmanager
    def _exclusive(
        self, operation: str, milliseconds: int, *, retain_on_unavailable: bool = False,
    ) -> Iterator[None]:
        # A shared lease throttles these commands across REST, workers and MCP processes.
        lock = self.redis.lock(f"{self.lock_prefix}:{operation}", timeout=milliseconds / 1000 + 15)
        try:
            acquired = lock.acquire(blocking=False)
        except RedisError:
            raise ServiceUnavailableError("The index operation lock is unavailable") from None
        if not acquired:
            raise ServiceUnavailableError("Another index operation is running", retry_after=5)
        release = True
        try:
            yield
        except ServiceUnavailableError:
            # On an ambiguous DDL outcome the server may still be finishing the command.
            release = not retain_on_unavailable
            raise
        finally:
            if release:
                with contextlib.suppress(RedisError):
                    lock.release()

    def _prepare(
        self, actor: Actor, cid: str, compact: bool | None, args: dict[str, Any],
    ) -> tuple[dict[str, Any], PreparedRecordSearch, list[dict[str, Any]]]:
        col = self.collections.get_collection(actor, cid, Scope.INDEXES_READ)
        use_compact = not args.get("fields") and (actor.is_mcp if compact is None else compact)
        prepared = self.search.prepare_structured_search(actor, col, compact=use_compact, **args)
        return col, prepared, self._visible(col, self._catalog())

    def explain(
        self, actor: Actor, cid: str, *, execution_stats: bool = False,
        compact: bool | None = None, **query_args: Any,
    ) -> dict[str, Any]:
        _, prepared, catalog = self._prepare(actor, cid, compact, query_args)
        return self._explain(prepared, catalog, execution_stats=execution_stats)

    def _explain(
        self, prepared: PreparedRecordSearch, catalog: list[dict[str, Any]], *,
        execution_stats: bool,
    ) -> dict[str, Any]:
        timeout = min(prepared.max_time_ms, self.settings.index_explain_max_time_ms)
        indexes = {i["name"] for i in catalog}
        verbosity = "executionStats" if execution_stats else "queryPlanner"
        metrics: dict[str, Any] = dict.fromkeys(_PLAN_METRICS)
        timed_out = False

        def run(mode: str) -> dict[str, Any]:
            with pymongo.timeout(timeout / 1000):
                return self.db.command({
                    "explain": prepared.query.command(self.records.name, timeout),
                    "verbosity": mode, "maxTimeMS": timeout,
                })

        with self._exclusive("explain", timeout * (2 if execution_stats else 1)):
            try:
                raw = run(verbosity)
            except PyMongoError as exc:
                if not (exc.timeout or getattr(exc, "code", None) == 50):
                    with _mongo_errors():
                        raise
                timed_out = True
                raw = {}
                if execution_stats:
                    # An expensive page can time out while its winning plan remains inspectable.
                    with contextlib.suppress(PyMongoError):
                        raw = run("queryPlanner")

        shard_results = raw.get("shards")
        reports = list(shard_results.values()) if isinstance(shard_results, dict) else [raw]
        stages: list[dict[str, Any]] = []
        execution_stages: list[dict[str, Any]] = []
        measured: list[dict[str, Any]] = []
        aggregation_sort = False
        for report in reports:
            pipeline = report.get("stages", [])
            cursor_stage: dict[str, Any] = next(
                (stage["$cursor"] for stage in pipeline if "$cursor" in stage), {}
            )
            planner = report.get("queryPlanner") or cursor_stage.get("queryPlanner") or {}
            stats = report.get("executionStats") or cursor_stage.get("executionStats") or {}
            stages.extend(_safe_plan(planner.get("winningPlan"), indexes))
            execution_stages.extend(_safe_plan(stats.get("executionStages"), indexes))
            if stats:
                measured.append(stats)
            aggregation_sort |= any("$sort" in stage for stage in pipeline)
        if measured and len(measured) == len(reports):
            for key in _PLAN_METRICS:
                values = [entry[key] for entry in measured if isinstance(entry.get(key), int)]
                if len(values) == len(reports):
                    metrics[key] = max(values) if key == "executionTimeMillis" else sum(values)

        stage_names = {s["stage"] for s in (*stages, *execution_stages)}
        return {
            "verbosity": verbosity, "timed_out": timed_out, "max_time_ms": timeout,
            "stages": stages[:96], "execution_stages": execution_stages[:96],
            "indexes_used": sorted({s["indexName"] for s in (*stages, *execution_stages)
                                    if "indexName" in s}),
            "COLLSCAN": bool(stage_names & {"COLLSCAN", "scan"}) if stages else None,
            "IXSCAN": bool(stage_names & {"IXSCAN", "ixseek", "ixscan", "EXPRESS_IXSCAN",
                                         "DISTINCT_SCAN", "COUNT_SCAN"}) if stages else None,
            "blocking_sort": bool(stage_names & {"SORT", "sort"} or aggregation_sort)
            if stages else None,
            **metrics,
        }

    def recommend(
        self, actor: Actor, cid: str, *, execution_stats: bool = False,
        compact: bool | None = None, **query_args: Any,
    ) -> dict[str, Any]:
        col, prepared, catalog = self._prepare(actor, cid, compact, query_args)
        plan = self._explain(prepared, catalog, execution_stats=execution_stats)
        ast = query_args.get("filter_ast") or {}

        def conjuncts(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
            if "and" in node:
                for item in node["and"]:
                    yield from conjuncts(item)
            elif "field" in node:
                yield node

        predicates = list(conjuncts(ast))
        eq: list[str] = []
        in_fields: list[str] = []
        ranges: list[str] = []
        for predicate in predicates:
            field = predicate["field"]
            op = predicate["op"].lower()
            value = predicate.get("value")
            if field == "id":
                continue  # MongoDB already indexes the unique _id.
            if op == "eq" and not isinstance(value, (dict, list)):
                eq.append(field)
            elif op == "in" and value and all(not isinstance(v, (dict, list)) for v in value):
                in_fields.append(field)
            elif op in {"gt", "gte", "lt", "lte", "between"}:
                ranges.append(field)

        physical_sort = prepared.query.sort
        sort_fields = [(prepared.sort_field, physical_sort[0][1])]
        if prepared.sort_field != "id":
            sort_fields.append(("id", physical_sort[-1][1]))
        directions = dict(sort_fields)
        prefix = list(dict.fromkeys([*eq, *in_fields]))
        ordered = [(field, directions.get(field, 1)) for field in prefix]
        ordered.extend(
            (field, direction) for field, direction in sort_fields if field not in prefix
        )
        if len(ordered) > 8:
            ordered = ordered[:8 - len(sort_fields)]
            ordered.extend(item for item in sort_fields if item[0] not in dict(ordered))

        keys = [(mongo_field_name(field), direction) for field, direction in ordered]
        candidates: list[dict[str, Any]] = []

        def suggest(
            public_keys: list[tuple[str, int]], reason: str,
            usable: list[dict[str, Any]],
        ) -> None:
            desired = [(mongo_field_name(field), order) for field, order in public_keys]
            existing = [
                i["name"] for i in usable
                if self._covers(i, desired, len(prefix), col)
            ]
            candidates.append({
                "keys": [
                    {"field": field, "direction": "asc" if d == 1 else "desc"}
                    for field, d in public_keys
                ],
                "physical_keys": [{"field": field, "direction": d} for field, d in desired],
                "partial_filter": _active_scope(col),
                "existing_indexes": existing,
                "status": "covered" if existing else "candidate",
                "reason": reason,
            })

        if prefix or not any(self._covers(index, keys, 0, col) for index in catalog):
            suggest(
                ordered,
                "Index equality and bounded IN predicates before the sort and _id "
                "tie-breaker. Verify whether MongoDB can merge IN intervals without a "
                "blocking sort for the actual values."
                if prefix else "Support the requested sort and _id tie-breaker.",
                catalog,
            )
        if ranges and not prefix and ranges[0] not in dict(sort_fields):
            suggest(
                [(ranges[0], 1), *sort_fields],
                "A selective range can reduce examined records at the cost of a blocking sort. "
                "Compare with the sort-first plan using representative values.",
                catalog,
            )
        return {
            "plan": plan, "recommendations": candidates,
            "notes": [
                "Recommendations are workload hypotheses. Compare executionStats before and after "
                "a build using the same filter, projection, sort, page size and cursor.",
                "OR and NOT branches are evaluated in the plan; no equality prefix is inferred "
                "from their leaves.",
            ],
        }

    @staticmethod
    def _covers(
        index: dict[str, Any], desired: list[tuple[str, Any]], equality_count: int,
        col: dict[str, Any],
    ) -> bool:
        if index.get("hidden") or index.get("sparse") or index.get("collation"):
            return False
        partial = index.get("partialFilterExpression")
        if partial is not None and partial != _active_scope(col):
            return False
        actual = _index_keys(index)
        scope = list(_active_scope(col))
        if [field for field, _ in actual[:len(scope)]] == scope:
            actual = actual[len(scope):]
        elif partial is None and desired != [("_id", 1)] and desired != [("_id", -1)]:
            # Matching a global data key alone can still scan records of every tenant.
            return False
        actual = actual[:len(desired)]
        if [field for field, _ in actual] != [field for field, _ in desired]:
            return False
        if any(direction not in (-1, 1) for _, direction in actual):
            return False
        suffix = list(zip(actual[equality_count:], desired[equality_count:], strict=True))
        return all(a[1] == d[1] for a, d in suffix) or all(a[1] == -d[1] for a, d in suffix)

    def _create_keys(
        self, col: dict[str, Any], request: IndexCreate,
    ) -> list[tuple[str, int]]:
        allowed = filterable_fields_for_collection(col)
        if allowed is not None:
            allowed = allowed | set(col.get("sortable_fields") or [])
        keys: list[tuple[str, int]] = []
        for key in request.keys:
            validate_field_name(key.field, allowed)
            field = mongo_field_name(key.field)
            if field.startswith("data."):
                checked_path(col, key.field)
            if any(field == existing for existing, _ in keys):
                raise ValidationError("Duplicate index key")
            keys.append((field, 1 if key.direction == "asc" else -1))
        if keys in [[("_id", 1)], [("_id", -1)]]:
            raise ConflictError("MongoDB already provides the _id index")
        return keys

    @staticmethod
    def _fingerprint(value: Any) -> str:
        return hashlib.sha256(json.dumps(value, default=str, sort_keys=True).encode()).hexdigest()

    def _binding(
        self, actor: Actor, col: dict[str, Any], operation: str, value: Any
    ) -> dict[str, Any]:
        return {
            "operation": f"record_index.{operation}", "actor": actor.principal_id,
            "credential": actor.credential, "client": actor.client_id,
            "grant": actor.grant_id, "key": actor.key_id, "mcp": actor.is_mcp,
            "database": self.db.name, "scope": _active_scope(col),
            "definition": self._fingerprint(value),
        }

    def _audit(
        self, actor: Actor, col: dict[str, Any], action: str, name: str, decision: str,
    ) -> None:
        self.audit.record(
            tenant=col["workspace_id"], actor_id=actor.principal_id,
            action=f"record_index.{action}", target=f"collection:{col['id']}",
            decision=decision, metadata={
                "index_name": name, "physical_collection": self.records.name,
                "credential": actor.credential, "client_id": actor.client_id,
                "key_id": actor.key_id,
            },
        )

    def _preview(
        self, actor: Actor, col: dict[str, Any], binding: dict[str, Any], name: str,
        operation: str,
    ) -> dict[str, Any]:
        token = sign_intent_token(
            {**binding, "index": name}, self.settings.intent_secret_key, _INTENT_SECONDS,
        )
        decoded = verify_intent_token(token, self.settings.intent_secret_key)
        assert decoded is not None
        self.intents.record_intent(decoded["jti"], datetime.now(UTC) + timedelta(
            seconds=_INTENT_SECONDS
        ))
        self._audit(actor, col, f"{operation}.preview", name, "allow")
        return {
            "applied": False, "name": name, "confirmation_token": token,
            "expires_in_seconds": _INTENT_SECONDS,
        }

    def _verify(
        self, token: str | None, binding: dict[str, Any],
    ) -> dict[str, Any]:
        decoded = verify_intent_token(token, self.settings.intent_secret_key) if token else None
        if not decoded or any(decoded.get(key) != value for key, value in binding.items()):
            raise AuthorizationError("Run a dry run and confirm the exact index operation")
        return decoded

    def _consume(self, decoded: dict[str, Any]) -> None:
        if not self.intents.consume(decoded["jti"]):
            raise AuthorizationError("The index confirmation token was already used")

    @staticmethod
    def _check_create(
        catalog: list[dict[str, Any]], scope: dict[str, Any], keys: list[tuple[str, int]],
    ) -> None:
        if not catalog:
            raise ConflictError("The physical records collection is unavailable")
        if any(_index_keys(i) == keys and i.get("partialFilterExpression") == scope
               for i in catalog):
            raise ConflictError("An index with these keys already exists for this collection")
        if len(catalog) >= 64:
            raise ConflictError("The physical records collection has reached MongoDB's index limit")

    def create(self, actor: Actor, cid: str, request: IndexCreate) -> dict[str, Any]:
        col = self.collections.get_collection(actor, cid, Scope.INDEXES_MANAGE)
        scope = _active_scope(col)
        keys = self._create_keys(col, request)
        binding = self._binding(actor, col, "create", [request.name, keys])
        definition = {
            "keys": [{"field": k, "direction": d} for k, d in keys],
            "partial_filter": scope, "physical_collection": self.records.name,
        }
        if request.dry_run:
            self._check_create(self._catalog(), scope, keys)
            name = f"dcix_{request.name}_{uuid4().hex}"
            return {**self._preview(actor, col, binding, name, "create"), **definition}

        timeout = self.settings.index_build_max_time_ms
        with self._exclusive("change", timeout, retain_on_unavailable=True):
            decoded = self._verify(request.confirmation_token, binding)
            name = decoded["index"]
            self._check_create(self._catalog(), scope, keys)
            self._consume(decoded)
            self._audit(actor, col, "create.requested", name, "allow")
            try:
                with _mongo_errors(), pymongo.timeout(timeout / 1000):
                    self.db.command({
                        "createIndexes": self.records.name,
                        "indexes": [{
                            "key": dict(keys), "name": name, "partialFilterExpression": scope,
                        }],
                        "maxTimeMS": timeout,
                    })
            except (ServiceUnavailableError, ConflictError, ValidationError):
                self._audit(actor, col, "create.failed", name, "deny")
                raise
            self._audit(actor, col, "create.applied", name, "allow")
        return {"applied": True, "name": name, **definition}

    def drop(self, actor: Actor, cid: str, request: IndexDrop) -> dict[str, Any]:
        col = self.collections.get_collection(actor, cid, Scope.INDEXES_MANAGE)

        def resolve() -> dict[str, Any]:
            index = next(
                (i for i in self._visible(col, self._catalog()) if i["name"] == request.name), None
            )
            if index is None:
                raise NotFoundError("Index not found for this collection")
            if not self._can_drop(col, index):
                raise AuthorizationError("This index is protected")
            return index

        if request.dry_run:
            index = resolve()
            binding = self._binding(actor, col, "drop", [_index_keys(index), request.name])
            return {
                "index": self._describe(col, index),
                **self._preview(actor, col, binding, request.name, "drop"),
            }

        if request.confirm_name != request.name:
            raise AuthorizationError("confirm_name must match the full physical index name")
        with self._exclusive(
            "change", self.settings.index_build_max_time_ms, retain_on_unavailable=True,
        ):
            index = resolve()
            binding = self._binding(actor, col, "drop", [_index_keys(index), request.name])
            decoded = self._verify(request.confirmation_token, binding)
            if decoded["index"] != request.name:
                raise AuthorizationError("The confirmation token is for a different index")
            self._consume(decoded)
            self._audit(actor, col, "drop.requested", request.name, "allow")
            try:
                with _mongo_errors(), pymongo.timeout(10):
                    self.db.command({
                        "dropIndexes": self.records.name, "index": request.name, "maxTimeMS": 5000,
                    })
            except ServiceUnavailableError:
                self._audit(actor, col, "drop.failed", request.name, "deny")
                raise
            self._audit(actor, col, "drop.applied", request.name, "allow")
        return {"applied": True, "name": request.name}
