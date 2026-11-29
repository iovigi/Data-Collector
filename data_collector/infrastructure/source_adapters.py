"""Read-only adapters for configured collection sources."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

import httpx
from bson import ObjectId
from bson.errors import InvalidId
from pydantic_core import to_jsonable_python
from pymongo import MongoClient
from pymongo.collection import Collection
from pymongo.errors import PyMongoError

from data_collector.domain.data_sources import (
    AzureBlobSource,
    ConfiguredSource,
    CustomSource,
    GoogleDriveSource,
    LocalFileSource,
    MongoDBSource,
    MySQLSource,
    PostgreSQLSource,
    SQLServerSource,
)
from data_collector.domain.exceptions import (
    AuthorizationError,
    ConflictError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)

_TIMEOUT_SECONDS = 5
MAX_SOURCE_PAGE_BYTES = 1_048_576


@dataclass(frozen=True)
class SourcePage:
    rows: list[dict[str, Any]]
    next_position: Any = None


class SourceAdapter(Protocol):
    """Implementations return an ordered page and an optional JSON-safe continuation."""

    def read_page(self, *, position: Any, limit: int) -> SourcePage: ...


def _collect_page(
    rows: Iterable[dict[str, Any]],
    limit: int,
    continuation: Callable[[dict[str, Any], int], Any],
) -> SourcePage:
    items: list[dict[str, Any]] = []
    remaining = MAX_SOURCE_PAGE_BYTES - 2
    last: dict[str, Any] = {}
    for row in rows:
        if len(items) == limit:
            return SourcePage(items, continuation(last, len(items)))
        normalized = to_jsonable_python(row, bytes_mode="base64", inf_nan_mode="null", fallback=str)
        size = len(json.dumps(normalized, ensure_ascii=False).encode()) + 2
        if size > remaining:
            if not items:
                raise PayloadTooLargeError("The source row exceeds the page size limit")
            return SourcePage(items, continuation(last, len(items)))
        items.append(normalized)
        last = row
        remaining -= size
    return SourcePage(items)


def _credential(env_name: str) -> str:
    from data_collector.infrastructure.source_registry import resolve_credential

    value = resolve_credential(env_name)
    if not value:
        raise ServiceUnavailableError("The source credentials are not configured")
    return value


def _local_file(source: LocalFileSource, file_root: str, max_bytes: int) -> bytes:
    if not file_root or not Path(file_root).is_absolute():
        raise ServiceUnavailableError("The local source root must be an absolute path")

    try:
        root = Path(file_root).resolve(strict=True)
        if Path(source.path).is_absolute():
            raise ValidationError("Local source paths must be relative to the configured root")
        path = (root / source.path).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValidationError("Local source must be a file inside the configured root")
        with path.open("rb") as stream:
            return stream.read(max_bytes + 1)
    except (OSError, RuntimeError) as exc:
        raise ServiceUnavailableError("The configured local file is unavailable") from exc


def _azure_blob(source: AzureBlobSource, max_bytes: int) -> bytes:
    try:
        from azure.core import MatchConditions
        from azure.core.exceptions import AzureError
        from azure.storage.blob import BlobClient
    except ImportError as exc:
        raise ServiceUnavailableError("Install the optional source connectors") from exc

    try:
        with BlobClient.from_connection_string(
            _credential(source.connection_env),
            container_name=source.container,
            blob_name=source.blob,
            connection_timeout=_TIMEOUT_SECONDS,
            read_timeout=_TIMEOUT_SECONDS,
            retry_total=0,
        ) as client:
            properties = client.get_blob_properties(timeout=_TIMEOUT_SECONDS)
            if properties.size > max_bytes:
                raise PayloadTooLargeError("The source file exceeds the configured size limit")
            if properties.size == 0:
                return b""
            return client.download_blob(
                offset=0,
                length=properties.size,
                etag=properties.etag,
                match_condition=MatchConditions.IfNotModified,
                max_concurrency=1,
                timeout=_TIMEOUT_SECONDS,
            ).readall()
    except (AzureError, ValueError) as exc:
        raise ServiceUnavailableError("Unable to read the configured Azure blob") from exc


def google_token(source: GoogleDriveSource, *, write: bool = False) -> str:
    try:
        import requests
        from google.auth.exceptions import GoogleAuthError
        from google.auth.transport.requests import Request
        from google.oauth2.service_account import Credentials
    except ImportError as exc:
        raise ServiceUnavailableError("Install the optional source connectors") from exc

    try:
        auth = Credentials.from_service_account_info(
            json.loads(_credential(source.credentials_env)),
            scopes=["https://www.googleapis.com/auth/drive" + ("" if write else ".readonly")],
        )
        with requests.Session() as session:
            request = Request(session=session)
            auth.refresh(
                lambda *args, **kwargs: request(
                    *args,
                    **{
                        **kwargs,
                        "timeout": _TIMEOUT_SECONDS,
                    },
                )
            )
        if not auth.token:
            raise ValueError("Missing Google access token")
        return str(auth.token)
    except (GoogleAuthError, ValueError, TypeError, KeyError) as exc:
        raise ServiceUnavailableError("Could not authenticate to Google Drive") from exc


def _google_drive(source: GoogleDriveSource, max_bytes: int) -> bytes:
    if not source.file_id:
        raise ValidationError("Configure a Google Drive file ID for reads")
    token = google_token(source)
    try:
        with httpx.stream(
            "GET",
            f"https://www.googleapis.com/drive/v3/files/{source.file_id}",
            params={"alt": "media", "supportsAllDrives": "true"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=_TIMEOUT_SECONDS,
        ) as response:
            response.raise_for_status()
            content = bytearray()
            for chunk in response.iter_bytes(chunk_size=65_536):
                if len(content) + len(chunk) > max_bytes:
                    raise PayloadTooLargeError("The source file exceeds the configured size limit")
                content.extend(chunk)
            return bytes(content)
    except httpx.HTTPError as exc:
        raise ServiceUnavailableError("Unable to read the configured Google Drive file") from exc


@dataclass(frozen=True)
class FileAdapter:
    load: Callable[[], bytes]
    format: str
    max_bytes: int

    def read_page(self, *, position: Any, limit: int) -> SourcePage:
        from data_collector.services.import_service import parse_import_rows

        raw = self.load()
        if len(raw) > self.max_bytes:
            raise PayloadTooLargeError("The source file exceeds the configured size limit")
        revision = hashlib.sha256(raw).hexdigest()
        offset = 0
        if position is not None:
            if position["revision"] != revision:
                raise ConflictError("The source file changed. Go back to the first page.")
            offset = position["offset"]
        rows = parse_import_rows(raw.removeprefix(b"\xef\xbb\xbf"), self.format) if raw else []
        return _collect_page(
            rows[offset : offset + limit + 1],
            limit,
            lambda _row, count: {"revision": revision, "offset": offset + count},
        )


@dataclass(frozen=True)
class PostgreSQLAdapter:
    source: PostgreSQLSource

    def _key(self, value: Any) -> int | str | UUID:
        match self.source.key_type:
            case "integer":
                if not isinstance(value, int) or isinstance(value, bool):
                    raise ValidationError("The PostgreSQL source key must be an integer")
                return value
            case "uuid":
                try:
                    return UUID(str(value))
                except ValueError as exc:
                    raise ValidationError("The PostgreSQL source key must be a UUID") from exc
            case "text":
                if not isinstance(value, str):
                    raise ValidationError("The PostgreSQL source key must be text")
                return value

    def read_page(self, *, position: Any, limit: int) -> SourcePage:
        try:
            import psycopg
            from psycopg import sql
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise ServiceUnavailableError("Install the optional source connectors") from exc

        name = sql.Identifier(self.source.db_schema, self.source.table)
        key = sql.Identifier(self.source.key)
        where = sql.SQL("WHERE {} > %s").format(key) if position is not None else sql.SQL("")
        statement = sql.SQL("SELECT * FROM {} {} ORDER BY {} ASC LIMIT %s").format(name, where, key)
        params = (self._key(position), limit + 1) if position is not None else (limit + 1,)
        try:
            with (
                psycopg.connect(
                    _credential(self.source.dsn_env),
                    row_factory=dict_row,
                    connect_timeout=_TIMEOUT_SECONDS,
                    options="-c default_transaction_read_only=on -c statement_timeout=5000",
                ) as connection,
                connection.cursor(name="dc_source_page") as cursor,
            ):
                cursor.itersize = 1
                cursor.execute(statement, params)

                def continuation(row: dict[str, Any], _count: int) -> str | int:
                    last = self._key(row[self.source.key])
                    return str(last) if isinstance(last, UUID) else last

                return _collect_page(cursor, limit, continuation)
        except psycopg.Error as exc:
            raise ServiceUnavailableError(
                "Unable to read the configured PostgreSQL source"
            ) from exc


@dataclass(frozen=True)
class MongoDBAdapter:
    source: MongoDBSource

    def _coerce_id(self, value: Any) -> ObjectId | int | str:
        if self.source.id_type == "object_id" and isinstance(value, (str, ObjectId)):
            try:
                return ObjectId(value)
            except (InvalidId, TypeError) as exc:
                raise ValidationError("The MongoDB source requires ObjectId keys") from exc
        if (
            self.source.id_type == "integer"
            and isinstance(value, int)
            and not isinstance(value, bool)
        ):
            return value
        if self.source.id_type == "text" and isinstance(value, str):
            return value
        raise ValidationError("The MongoDB source key does not match its configured type")

    def read_page(self, *, position: Any, limit: int) -> SourcePage:
        query = {"_id": {"$gt": self._coerce_id(position)}} if position is not None else {}
        timeout = _TIMEOUT_SECONDS * 1000
        client: MongoClient[Any]
        try:
            with MongoClient(
                _credential(self.source.uri_env),
                serverSelectionTimeoutMS=timeout,
                connectTimeoutMS=timeout,
                socketTimeoutMS=timeout,
                timeoutMS=timeout,
                tz_aware=True,
            ) as client:
                collection: Collection[dict[str, Any]] = client[self.source.database][
                    self.source.collection
                ]
                with (
                    collection.find(query)
                    .sort("_id", 1)
                    .limit(limit + 1)
                    .batch_size(1)
                    .max_time_ms(timeout)
                ) as cursor:

                    def continuation(row: dict[str, Any], _count: int) -> str | int:
                        last = self._coerce_id(row["_id"])
                        return str(last) if isinstance(last, ObjectId) else last

                    return _collect_page(cursor, limit, continuation)
        except PyMongoError as exc:
            raise ServiceUnavailableError("Unable to read the configured MongoDB source") from exc

    def insert_rows(self, columns: list[str], rows: list[tuple[Any, ...]]) -> None:
        from pymongo.write_concern import WriteConcern

        if self.source.write_uri_env is None:
            raise AuthorizationError("This MongoDB source has no write credentials")
        docs = [dict(zip(columns, row, strict=True)) for row in rows]
        for doc in docs:
            doc["_id"] = self._coerce_id(doc["_id"])
        timeout = _TIMEOUT_SECONDS * 1000
        client: MongoClient[dict[str, Any]]
        try:
            with (
                MongoClient(
                    _credential(self.source.write_uri_env),
                    serverSelectionTimeoutMS=timeout,
                    connectTimeoutMS=timeout,
                    timeoutMS=15000,
                ) as client,
                client.start_session() as session,
                session.start_transaction(write_concern=WriteConcern("majority")),
            ):
                destination: Collection[dict[str, Any]] = client[self.source.database][
                    self.source.collection
                ]
                destination.insert_many(docs, ordered=True, session=session)
        except PyMongoError as exc:
            raise ServiceUnavailableError(
                "The MongoDB destination rejected the batch. Check its replica set, "
                "write permissions and record keys before retrying."
            ) from exc


def build_source_adapter(
    source: ConfiguredSource, *, file_root: str, max_file_bytes: int
) -> SourceAdapter:
    match source:
        case LocalFileSource():
            return FileAdapter(
                lambda: _local_file(source, file_root, max_file_bytes),
                source.format,
                max_file_bytes,
            )
        case AzureBlobSource():
            return FileAdapter(
                lambda: _azure_blob(source, max_file_bytes), source.format, max_file_bytes
            )
        case GoogleDriveSource():
            return FileAdapter(
                lambda: _google_drive(source, max_file_bytes), source.format, max_file_bytes
            )
        case PostgreSQLSource():
            return PostgreSQLAdapter(source)
        case MySQLSource() | SQLServerSource():
            from data_collector.infrastructure.sql_sources import SQLReadAdapter

            return SQLReadAdapter(source)
        case MongoDBSource():
            return MongoDBAdapter(source)
        case CustomSource():
            raise ServiceUnavailableError("The custom source adapter is not registered")
