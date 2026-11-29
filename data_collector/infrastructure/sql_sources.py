"""Read and manage explicitly configured SQL destinations."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from data_collector.domain.data_sources import SQLSource
from data_collector.domain.exceptions import (
    AuthorizationError,
    BatchRolledBackError,
    ServiceUnavailableError,
    ValidationError,
)
from data_collector.domain.pipelines import ForeignKey, SchemaOperation
from data_collector.infrastructure.source_adapters import SourcePage, _collect_page, _credential

_TYPES = {
    "postgresql": {
        "integer": "BIGINT",
        "decimal": "NUMERIC",
        "text": "TEXT",
        "boolean": "BOOLEAN",
        "timestamp": "TIMESTAMPTZ",
        "uuid": "UUID",
    },
    "mysql": {
        "integer": "BIGINT",
        "decimal": "DECIMAL(38, 12)",
        "text": "VARCHAR(255)",
        "boolean": "BOOLEAN",
        "timestamp": "DATETIME(6)",
        "uuid": "CHAR(36)",
    },
    "sqlserver": {
        "integer": "BIGINT",
        "decimal": "DECIMAL(38, 12)",
        "text": "NVARCHAR(400)",
        "boolean": "BIT",
        "timestamp": "DATETIMEOFFSET",
        "uuid": "UNIQUEIDENTIFIER",
    },
}


def _quote(kind: str, value: str) -> str:
    if kind == "mysql":
        return "`" + value.replace("`", "``") + "`"
    if kind == "sqlserver":
        return "[" + value.replace("]", "]]") + "]"
    return '"' + value.replace('"', '""') + '"'


def _table(source: SQLSource, name: str) -> str:
    return ".".join(_quote(source.kind, part) for part in (source.db_schema, name))


@contextmanager
def _connection(
    source: SQLSource, *, write: bool = False, admin: bool = False, batch: bool = False
) -> Iterator[Any]:
    env = source.write_dsn_env if write else source.dsn_env
    if admin:
        env = source.admin_dsn_env
    if env is None:
        raise AuthorizationError("This source has no credentials for the requested operation")
    raw = _credential(env)
    try:
        match source.kind:
            case "postgresql":
                import psycopg

                readonly = "off" if write or admin else "on"
                connection = psycopg.connect(
                    raw,
                    connect_timeout=5,
                    autocommit=admin,
                    options=(
                        f"-c default_transaction_read_only={readonly} -c statement_timeout=15000"
                    ),
                )
                errors: type[Exception] = psycopg.Error
            case "mysql":
                import pymysql

                opts = json.loads(raw)
                connection = pymysql.connect(
                    host=opts["host"],
                    user=opts["user"],
                    password=opts["password"],
                    port=int(opts.get("port", 3306)),
                    database=opts.get("database") if admin else source.db_schema,
                    connect_timeout=5,
                    read_timeout=15,
                    write_timeout=15,
                    charset="utf8mb4",
                    cursorclass=pymysql.cursors.Cursor if write else pymysql.cursors.SSCursor,
                    autocommit=admin,
                    ssl_ca=opts.get("ssl_ca"),
                    ssl_verify_cert=bool(opts.get("ssl_ca")),
                    ssl_verify_identity=bool(opts.get("ssl_ca")),
                )
                errors = pymysql.Error
            case "sqlserver":
                import pytds

                opts = json.loads(raw)
                connection = pytds.connect(
                    server=opts["host"],
                    user=opts["user"],
                    password=opts["password"],
                    database=opts.get("database", "master") if admin else opts["database"],
                    port=int(opts.get("port", 1433)),
                    login_timeout=5,
                    timeout=15,
                    autocommit=admin,
                    cafile=opts.get("ssl_ca"),
                    validate_host=True,
                    readonly=not (write or admin),
                    disable_connect_retry=True,
                )
                errors = pytds.Error
            case _:
                raise ValidationError("Unsupported SQL connector")
    except (ImportError, KeyError, TypeError, ValueError) as exc:
        raise ServiceUnavailableError(
            "The SQL connector or connection settings are unavailable"
        ) from exc
    except Exception as exc:
        raise ServiceUnavailableError("Could not connect to the configured SQL endpoint") from exc

    committing = False
    try:
        if write and source.kind in {"mysql", "sqlserver"}:
            with connection.cursor() as cursor:
                if source.kind == "mysql":
                    cursor.execute("SET SESSION lock_wait_timeout = 5")
                    cursor.execute(
                        "SET SESSION sql_mode = CONCAT_WS(',', @@sql_mode, 'STRICT_ALL_TABLES')"
                    )
                else:
                    cursor.execute("SET LOCK_TIMEOUT 5000")
                    cursor.execute("SET XACT_ABORT ON")
        yield connection
        if write and not admin:
            committing = True
            connection.commit()
    except errors as exc:
        if batch and not committing:
            try:
                connection.rollback()
            except errors:
                pass
            else:
                raise BatchRolledBackError(
                    "The SQL batch was rolled back. Check destination constraints before retrying."
                ) from exc
        raise ServiceUnavailableError(
            "The SQL server rejected the operation. Check destination permissions, "
            "constraints and connection status before retrying."
        ) from exc
    finally:
        connection.close()


@dataclass(frozen=True)
class SQLReadAdapter:
    source: SQLSource

    def read_page(self, *, position: Any, limit: int) -> SourcePage:
        qkey = _quote(self.source.kind, self.source.key)
        where = f" WHERE {qkey} > %s" if position is not None else ""
        suffix = (
            " OFFSET 0 ROWS FETCH NEXT %s ROWS ONLY"
            if self.source.kind == "sqlserver"
            else " LIMIT %s"
        )
        # Interpolated names are quoted identifiers and row values use parameters.
        statement = (
            f"SELECT * FROM {_table(self.source, self.source.table)}"  # noqa: S608  # nosec B608
            f"{where} ORDER BY {qkey} ASC{suffix}"
        )
        params = (position, limit + 1) if position is not None else (limit + 1,)
        with _connection(self.source) as connection, connection.cursor() as cursor:
            cursor.execute(statement, params)
            columns = [column[0] for column in cursor.description]

            def rows() -> Iterator[dict[str, Any]]:
                while (row := cursor.fetchone()) is not None:
                    yield dict(zip(columns, row, strict=True))

            def continuation(row: dict[str, Any], _count: int) -> int | str:
                value = row[self.source.key]
                if self.source.key_type == "integer" and type(value) is int:
                    return value
                if self.source.key_type in {"text", "uuid"} and isinstance(value, (str, UUID)):
                    return str(value)
                raise ValidationError("The SQL source key does not match its configured type")

            return _collect_page(rows(), limit, continuation)


def insert_rows(source: SQLSource, columns: list[str], rows: list[tuple[Any, ...]]) -> None:
    if not rows:
        return
    kind = source.kind
    names = ", ".join(_quote(kind, col) for col in columns)
    placeholders = ", ".join("%s" for _ in columns)
    # Only configured or validated identifiers are interpolated.
    statement = f"INSERT INTO {_table(source, source.table)} ({names}) VALUES ({placeholders})"  # noqa: S608  # nosec B608
    with _connection(source, write=True, batch=True) as connection, connection.cursor() as cursor:
        if kind == "mysql":
            cursor.execute(
                "SELECT ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s "
                "AND TABLE_NAME = %s",
                (source.db_schema, source.table),
            )
            engine = cursor.fetchone()
            if not engine or str(engine[0]).lower() != "innodb":
                raise ValidationError("MySQL destinations require a transactional InnoDB table")
        cursor.executemany(statement, rows)


def _foreign_key(source: SQLSource, key: ForeignKey) -> str:
    kind = source.kind
    return (
        f"FOREIGN KEY ({_quote(kind, key.column)}) "
        f"REFERENCES {_table(source, key.references_table)} "
        f"({_quote(kind, key.references_column)})"
    )


def schema_operation(source: SQLSource, request: SchemaOperation) -> str:
    """Render or execute one create-only database change."""
    if not source.allow_schema_changes:
        raise AuthorizationError("Schema changes are disabled for this source")
    kind = source.kind
    table = _table(source, source.table)
    admin = request.operation == "create_database"
    match request.operation:
        case "create_database":
            if not (source.admin_dsn_env and source.provision_database):
                raise ValidationError(
                    "Select a source with a configured admin connection and database"
                )
            statement = f"CREATE DATABASE {_quote(kind, source.provision_database)}"
        case "create_table":
            if source.key not in {col.name for col in request.columns}:
                raise ValidationError("The table must include the configured pagination key")
            expected = {"integer": "integer", "text": "text", "uuid": "uuid"}[source.key_type]
            if not any(col.name == source.key and col.type == expected for col in request.columns):
                raise ValidationError("The pagination key column must match its configured type")
            definitions = [
                f"{_quote(kind, col.name)} {_TYPES[kind][col.type]}"
                f"{' NOT NULL' if not col.nullable or col.name == source.key else ''}"
                for col in request.columns
            ]
            definitions.append(f"PRIMARY KEY ({_quote(kind, source.key)})")
            definitions.extend(_foreign_key(source, fk) for fk in request.foreign_keys)
            engine = " ENGINE=InnoDB" if kind == "mysql" else ""
            statement = f"CREATE TABLE {table} ({', '.join(definitions)}){engine}"
        case "add_foreign_key":
            statement = f"ALTER TABLE {table} ADD {_foreign_key(source, request.foreign_keys[0])}"
    if request.apply:
        with (
            _connection(source, write=True, admin=admin) as connection,
            connection.cursor() as cursor,
        ):
            cursor.execute(statement)  # noqa: S608 - only compiled application-owned DDL
    return statement
