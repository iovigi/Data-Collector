"""Inspect and change indexes within a configured database table or collection."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from pymongo import MongoClient
from pymongo.collection import Collection
from pymongo.errors import PyMongoError

from data_collector.domain.data_sources import MongoDBSource, SQLSource
from data_collector.domain.exceptions import ConflictError, ServiceUnavailableError, ValidationError
from data_collector.domain.source_indexes import INDEX_METHODS, IndexChange, IndexDefinition
from data_collector.infrastructure.source_adapters import _credential
from data_collector.infrastructure.sql_sources import _connection, _quote, _table

_CATALOG = {
    "postgresql": """
        SELECT idx.relname, pg_get_indexdef(idx.oid),
               NOT ix.indisprimary
               AND NOT ix.indisreplident
               AND NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conindid = idx.oid)
        FROM pg_index ix
        JOIN pg_class tbl ON tbl.oid = ix.indrelid
        JOIN pg_class idx ON idx.oid = ix.indexrelid
        JOIN pg_namespace ns ON ns.oid = tbl.relnamespace
        WHERE ns.nspname = %s AND tbl.relname = %s
        ORDER BY idx.relname
    """,
    "mysql": """
        SELECT INDEX_NAME, INDEX_TYPE, INDEX_NAME <> 'PRIMARY', COLUMN_NAME,
               COLLATION, NON_UNIQUE
        FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
        ORDER BY INDEX_NAME, SEQ_IN_INDEX
    """,
    "sqlserver": """
        SELECT i.name, i.type_desc,
               CASE WHEN i.type IN (2, 6) AND i.is_primary_key = 0 AND i.is_unique_constraint = 0
                    THEN 1 ELSE 0 END,
               c.name, ic.is_descending_key, i.is_unique
        FROM sys.indexes i
        JOIN sys.tables t ON i.object_id = t.object_id
        JOIN sys.schemas s ON t.schema_id = s.schema_id
        LEFT JOIN sys.index_columns ic ON i.object_id = ic.object_id AND i.index_id = ic.index_id
        LEFT JOIN sys.columns c ON ic.object_id = c.object_id AND ic.column_id = c.column_id
        WHERE s.name = %s AND t.name = %s AND i.name IS NOT NULL
        ORDER BY i.name, ic.key_ordinal, ic.index_column_id
    """,
}


def _entry(name: str, definition: str, manageable: bool) -> dict[str, Any]:
    return {
        "name": name,
        "definition": definition,
        "manageable": bool(manageable and re.fullmatch(r"[A-Za-z0-9_-]{1,63}", name)),
    }


def _sql_catalog(source: SQLSource, cursor: Any) -> list[dict[str, Any]]:
    cursor.execute(_CATALOG[source.kind], (source.db_schema, source.table))
    indexes: dict[str, dict[str, Any]] = {}
    for name, description, manageable, *details in cursor:
        if name not in indexes:
            if details:
                unique = not details[2] if source.kind == "mysql" else details[2]
                description = ("UNIQUE " if unique else "") + description
            indexes[name] = _entry(name, description, manageable)
        if details and details[0]:
            field, direction, _ = details
            descending = direction == "D" if source.kind == "mysql" else direction
            indexes[name]["definition"] += f" · {field}{' DESC' if descending else ''}"
    return list(indexes.values())


@contextmanager
def _mongo_collection(source: MongoDBSource, apply: bool) -> Iterator[Collection[Any]]:
    alias = source.write_uri_env if apply else source.uri_env
    assert alias is not None
    client: MongoClient[Any]
    try:
        with MongoClient(
            _credential(alias), serverSelectionTimeoutMS=5000, timeoutMS=15000
        ) as client:
            yield client[source.database][source.collection]
    except PyMongoError as exc:
        raise ServiceUnavailableError(
            "MongoDB rejected the index operation. Check permissions and index compatibility."
        ) from exc


def _mongo_catalog(collection: Collection[Any]) -> list[dict[str, Any]]:
    return [
        _entry(
            index["name"],
            ("UNIQUE " if index.get("unique") else "")
            + ", ".join(f"{field} {order}" for field, order in index["key"].items()),
            index["name"] != "_id_"
            and not index.get("clustered")
            and not index.get("prepareUnique"),
        )
        for index in collection.list_indexes()
    ]


def list_indexes(source: MongoDBSource | SQLSource) -> list[dict[str, Any]]:
    if isinstance(source, MongoDBSource):
        with _mongo_collection(source, False) as collection:
            return _mongo_catalog(collection)
    with _connection(source) as connection, connection.cursor() as cursor:
        return _sql_catalog(source, cursor)


def _check_catalog(request: IndexChange, indexes: list[dict[str, Any]]) -> None:
    by_name = {index["name"]: index for index in indexes}
    old = request.existing_name
    if old and (old not in by_name or not by_name[old]["manageable"]):
        raise ValidationError("Select an existing index that can be changed on this source")
    if request.definition and request.definition.name != old and request.definition.name in by_name:
        raise ConflictError("An index with that name already exists on this source")


def _sql_steps(source: SQLSource, request: IndexChange) -> list[str]:
    kind = source.kind
    table = _table(source, source.table)
    drop = create = ""
    if old := request.existing_name:
        name = _quote(kind, old)
        if kind == "postgresql":
            drop = f"DROP INDEX {_quote(kind, source.db_schema)}.{name}"
        elif kind == "mysql":
            drop = f"DROP INDEX {name}"
        else:
            drop = f"DROP INDEX {name} ON {table}"

    if spec := request.definition:
        name = _quote(kind, spec.name)
        columns = ", ".join(
            _quote(kind, key.field) + (" DESC" if key.order == "desc" else "") for key in spec.keys
        )
        unique = "UNIQUE " if spec.unique else ""
        if kind == "postgresql":
            create = f"CREATE {unique}INDEX {name} ON {table} USING {spec.method} ({columns})"
        elif kind == "mysql":
            modifier = spec.method.upper() + " " if spec.method != "btree" else unique
            create = f"ADD {modifier}INDEX {name} ({columns})"
        else:
            storage = "COLUMNSTORE " if spec.method == "columnstore" else ""
            create = f"CREATE {unique}NONCLUSTERED {storage}INDEX {name} ON {table} ({columns})"
    clauses = [clause for clause in (drop, create) if clause]
    if kind == "mysql":
        return [f"ALTER TABLE {table} {', '.join(clauses)}"]
    return clauses


def _mongo_keys(spec: IndexDefinition) -> list[tuple[str, int | str]]:
    return [
        (
            key.field,
            (1 if key.order == "asc" else -1) if spec.method == "btree" else spec.method,
        )
        for key in spec.keys
    ]


def change_index(source: MongoDBSource | SQLSource, request: IndexChange) -> list[str]:
    spec = request.definition
    if spec and spec.method not in INDEX_METHODS[source.kind]:
        raise ValidationError("This index method is unavailable for the selected database")
    if spec and isinstance(source, SQLSource) and any("." in key.field for key in spec.keys):
        raise ValidationError("Supply column names on the configured table")
    if isinstance(source, MongoDBSource):
        return _change_mongo(source, request)

    steps = _sql_steps(source, request)
    with _connection(source, write=request.apply) as connection, connection.cursor() as cursor:
        if request.apply and source.kind == "postgresql":
            # PostgreSQL drops by schema and name. Lock the target table before checking ownership.
            table = _table(source, source.table)
            cursor.execute(f"LOCK TABLE {table} IN SHARE UPDATE EXCLUSIVE MODE")  # noqa: S608
        _check_catalog(request, _sql_catalog(source, cursor))
        if source.kind == "mysql" and request.operation == "replace":
            cursor.execute(
                "SELECT ENGINE FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
                (source.db_schema, source.table),
            )
            engine = cursor.fetchone()
            if not engine or engine[0] != "InnoDB":
                raise ValidationError("Replacing a MySQL index requires an InnoDB table")
        if request.apply:
            for statement in steps:
                cursor.execute(statement)
    return steps


def _change_mongo(source: MongoDBSource, request: IndexChange) -> list[str]:
    steps = []
    spec, old = request.definition, request.existing_name
    if spec is not None:
        if spec.name == old:
            raise ValidationError("Use a new name for a MongoDB replacement index")
        if spec.name == "_id_":
            raise ValidationError("The MongoDB _id index is managed by the database")
        steps.append(
            "Create index "
            + json.dumps(spec.name)
            + " on "
            + json.dumps(_mongo_keys(spec))
            + (" (unique)" if spec.unique else "")
        )
    if old:
        steps.append("Drop index " + json.dumps(old))
    with _mongo_collection(source, request.apply) as collection:
        _check_catalog(request, _mongo_catalog(collection))
        if request.apply:
            if spec is not None:
                options: dict[str, Any] = {"unique": True} if spec.unique else {}
                collection.create_index(_mongo_keys(spec), name=spec.name, **options)
            if old:
                try:
                    collection.drop_index(old)
                except PyMongoError as exc:
                    raise ServiceUnavailableError(
                        "MongoDB did not confirm removal of the original index. "
                        "Refresh the index list before retrying."
                    ) from exc
    return steps
