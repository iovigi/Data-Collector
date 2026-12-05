"""Projected reads and original-byte downloads for managed records."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import mimetypes
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import BoundedSemaphore
from time import time
from typing import Any
from urllib.parse import urlsplit

from bson import ObjectId
from gridfs import GridFS, NoFile
from pydantic_core import to_jsonable_python
from pymongo import timeout
from pymongo.collection import Collection
from pymongo.database import Database
from redis.exceptions import RedisError

from data_collector.config import Settings
from data_collector.domain.exceptions import (
    AuthenticationError,
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from data_collector.domain.identities import Actor, PrincipalType, Scope
from data_collector.domain.record_fields import (
    checked_path,
    field_readable,
    is_attachment_name,
    is_attachment_value,
    redact_data,
    value_at,
)
from data_collector.infrastructure.auxiliary_cache import AuxiliaryCache
from data_collector.infrastructure.repositories.base import serialize_doc, to_object_id
from data_collector.infrastructure.repositories.tenant_repo import ApiKeyRepository
from data_collector.services.audit_service import AuditService
from data_collector.services.collection_service import CollectionService

CHUNK_BYTES = 64 * 1024
_ENCODING_BLOCK = 128 * 1024
_METADATA = {
    "_id": 1,
    "workspace_id": 1,
    "project_id": 1,
    "collection_id": 1,
    "version": 1,
    "created_at": 1,
    "updated_at": 1,
    "created_by": 1,
    "deleted_at": 1,
    "source": 1,
}
_DATA_URI = re.compile(r"\Adata:([^;,]*)(?:;[^,;]*)*;base64,", re.I)
_MIME = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*\Z", re.I)
_UNWRAPPED_BASE64 = re.compile(r"[A-Za-z0-9+/_-]*={0,2}\Z")
_CAPABILITY = re.compile(r"[A-Za-z0-9_-]{43}\Z")


def _decode_blocks(value: str, offset: int) -> Iterator[bytes]:
    # Strip whitespace a block at a time for legacy MIME-wrapped Base64.
    tail = ""
    ended = False
    for start in range(offset, len(value), _ENCODING_BLOCK):
        part = tail + "".join(value[start : start + _ENCODING_BLOCK].split())
        if not part:
            continue
        if ended:
            raise ValidationError("Invalid Base64 data after padding")
        length = len(part) - len(part) % 4
        block, tail = part[:length], part[length:]
        if not block:
            continue
        pad = block.find("=")
        if pad != -1:
            if len(block) - pad > 2 or tail:
                raise ValidationError("Invalid Base64 padding")
            ended = True
        try:
            yield base64.b64decode(block.translate(str.maketrans("-_", "+/")), validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValidationError("Attachment contains invalid Base64") from exc
    if tail:
        if len(tail) == 1 or "=" in tail:
            raise ValidationError("Invalid Base64 length")
        try:
            yield base64.b64decode(tail + "=" * (4 - len(tail)), altchars=b"-_", validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValidationError("Attachment contains invalid Base64") from exc


def _name(value: Any, fallback: str) -> str:
    if isinstance(value, str) and value.strip():
        basename = re.split(r"[/\\]", value)[-1]
        clean = "".join(c for c in basename if ord(c) >= 32 and ord(c) != 127).strip()
        if clean and clean not in {".", ".."}:
            return clean[:240]
    return fallback[:240] or "attachment.bin"


@dataclass(frozen=True)
class Attachment:
    field: str
    encoding: str
    filename: str
    mime_type: str
    version: int
    inline: str | bytes | None = None
    base64_start: int = 0
    file_id: ObjectId | None = None
    direct_string: bool = False


class RecordAttachments:
    def __init__(
        self,
        db: Database[Any],
        settings: Settings,
        collections: CollectionService,
        keys: ApiKeyRepository,
        audit: AuditService,
        cache: AuxiliaryCache,
    ) -> None:
        self._db = db
        self._settings = settings
        self._collections = collections
        self._keys = keys
        self._audit = audit
        self._cache = cache
        self._slots = BoundedSemaphore(settings.mcp_attachment_concurrency)

    @contextmanager
    def slot(self) -> Iterator[None]:
        if not self._slots.acquire(blocking=False):
            raise ServiceUnavailableError("Attachment concurrency limit reached", retry_after=3)
        try:
            yield
        finally:
            self._slots.release()

    def _record_scope(
        self,
        actor: Actor,
        cid: str,
        rid: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        col = self._collections.get_collection(actor, cid, required_scope=Scope.RECORDS_READ)
        return col, {
            "_id": to_object_id(rid, "record_id"),
            "workspace_id": col["workspace_id"],
            "project_id": col["project_id"],
            "collection_id": cid,
            "deleted_at": None,
        }

    def _find(self, query: dict[str, Any], projection: dict[str, Any]) -> dict[str, Any]:
        with timeout(5):
            item = self._db.records.find_one(query, projection)
        if item is None:
            raise NotFoundError("Record not found")
        return dict(item)

    def metadata(
        self,
        actor: Actor,
        cid: str,
        rid: str,
        *,
        attachment_candidates: bool = False,
    ) -> dict[str, Any]:
        col, query = self._record_scope(actor, cid, rid)
        projection: dict[str, Any] = {
            **_METADATA,
            "fields": {
                "$map": {
                    "input": {"$objectToArray": {"$ifNull": ["$data", {}]}},
                    "as": "field",
                    "in": "$$field.k",
                }
            },
        }
        if attachment_candidates:
            projection["fields"]["$map"]["in"] = {
                "name": "$$field.k",
                "candidate": {
                    "$or": [
                        {"$eq": [{"$type": "$$field.v"}, "binData"]},
                        {"$eq": ["$$field.v.storage", "gridfs"]},
                        {"$eq": [{"$type": "$$field.v.content_base64"}, "string"]},
                        {"$eq": [{"$type": "$$field.v.base64"}, "string"]},
                        {
                            "$cond": [
                                {"$eq": [{"$type": "$$field.v"}, "string"]},
                                {
                                    "$regexMatch": {
                                        "input": {"$substrCP": ["$$field.v", 0, 256]},
                                        "regex": r"^data:[^,]{0,240};base64,",
                                        "options": "i",
                                    }
                                },
                                False,
                            ]
                        },
                    ]
                },
            }
        if isinstance(self._db.records, Collection):
            with timeout(5):
                row = next(
                    self._db.records.aggregate(
                        [{"$match": query}, {"$project": projection}],
                        maxTimeMS=5000,
                    ),
                    None,
                )
        else:  # Test database adapters may not implement aggregation expressions.
            row = self._find(query, {**_METADATA, "data": 1})
            values = row.pop("data", {})
            row["fields"] = (
                [
                    {"name": name, "candidate": is_attachment_value(value)}
                    for name, value in values.items()
                ]
                if attachment_candidates
                else list(values)
            )
        if row is None:
            raise NotFoundError("Record not found")
        if attachment_candidates:
            row["fields"] = [
                item["name"]
                for item in row["fields"]
                if field_readable(col, item["name"])
                and (item["candidate"] or is_attachment_name(item["name"]))
            ]
        else:
            row["fields"] = [field for field in row["fields"] if field_readable(col, field)]
        row.setdefault("version", 1)
        return serialize_doc(row) or {}

    def fields(self, actor: Actor, cid: str, rid: str, fields: list[str]) -> dict[str, Any]:
        if not 1 <= len(fields) <= 64:
            raise ValidationError("Request between 1 and 64 record field paths")
        col, query = self._record_scope(actor, cid, rid)
        paths = {checked_path(col, field) for field in fields}
        # A parent projection already contains its children. Mongo rejects conflicting paths.
        roots: list[str] = []
        for field in sorted(paths, key=lambda path: (path.count("."), path)):
            # Array indices are handled by selecting the parent; Mongo find projections
            # preserve arrays but cannot project an indexed element without reshaping them.
            for index, segment in enumerate(field.split(".")):
                if index and segment.isascii() and segment.isdecimal():
                    field = ".".join(field.split(".")[:index])
                    break
            if not any(field == root or field.startswith(root + ".") for root in roots):
                roots.append(field)
        row = self._find(query, {**_METADATA, **{f"data.{field}": 1 for field in roots}})
        result = redact_data(col, row.pop("data", {}))
        row = serialize_doc(row) or {}
        # Per-path JSON preserves arrays and objects, with BSON binary encoded for JSON.
        row["fields"] = to_jsonable_python(
            {field: value_at(result, field) for field in sorted(paths)},
            bytes_mode="base64",
            inf_nan_mode="null",
            fallback=str,
        )
        return row

    def _load(
        self,
        actor: Actor,
        cid: str,
        rid: str,
        field: str,
        version: int | None,
        *,
        with_metadata: bool,
    ) -> tuple[dict[str, Any], dict[str, Any], Any]:
        col, query = self._record_scope(actor, cid, rid)
        path = checked_path(col, field)
        segments = path.split(".")
        root = path
        for index, segment in enumerate(segments):
            if index and segment.isascii() and segment.isdecimal():
                root = ".".join(segments[:index])
                break
        projection = {"version": 1, f"data.{root}": 1}
        if with_metadata and "." not in field:
            stem = re.sub(r"(?:[_-](?:base64|b64))$", "", field, flags=re.I)
            for name in (
                "filename",
                "file_name",
                "mime_type",
                "content_type",
                stem + "_filename",
                stem + "_file_name",
                stem + "_mime_type",
                stem + "_content_type",
            ):
                if name != root and field_readable(col, name):
                    projection[f"data.{name}"] = 1
        doc = self._find(query, projection)
        if version is not None and int(doc.get("version") or 1) != version:
            raise ConflictError("Record changed. Request metadata again before resuming.")
        data = doc.get("data") or {}
        value = value_at(data, path)
        if value is None:
            raise NotFoundError("Record field not found")
        return query, doc, redact_data(col, value, path)

    def _attachment(
        self,
        actor: Actor,
        cid: str,
        rid: str,
        field: str,
        version: int | None = None,
    ) -> tuple[dict[str, Any], Attachment]:
        scope, doc, value = self._load(actor, cid, rid, field, version, with_metadata=True)
        data = doc.get("data") or {}
        stem = re.sub(r"(?:[_-](?:base64|b64))$", "", field, flags=re.I)
        filename = data.get(stem + "_filename") or data.get(stem + "_file_name")
        filename = filename or data.get("filename") or data.get("file_name")
        mime = data.get(stem + "_mime_type") or data.get(stem + "_content_type")
        mime = mime or data.get("mime_type") or data.get("content_type")
        record_version = int(doc.get("version") or 1)
        file_id = None
        direct_string = isinstance(value, str) and "." not in field
        offset = 0
        if isinstance(value, dict):
            filename = value.get("filename") or value.get("name") or filename
            mime = value.get("mime_type") or value.get("content_type") or mime
            if value.get("storage") == "gridfs":
                file_id = to_object_id(str(value.get("file_id")), "file_id")
                with timeout(5):
                    item = self._db["fs.files"].find_one(
                        {
                            "_id": file_id,
                            "metadata.workspace_id": scope["workspace_id"],
                            "metadata.project_id": scope["project_id"],
                            "metadata.collection_id": cid,
                            "metadata.record_id": rid,
                            "metadata.field": field,
                        }
                    )
                if item is None:
                    raise NotFoundError("Attachment not found")
                if item["length"] > self._settings.mcp_attachment_max_bytes:
                    raise PayloadTooLargeError("Attachment exceeds the configured file size limit")
                filename = item.get("filename") or filename
                mime = (item.get("metadata") or {}).get("mime_type") or mime
                encoding = "gridfs"
                value = None
            else:
                value = value.get("content_base64", value.get("base64"))
        if file_id is None:
            if isinstance(value, str):
                match = _DATA_URI.match(value[:256])
                if match:
                    mime = mime or match[1]
                    offset = match.end()
                if not mime and value[offset : offset + 7] == "JVBERi0":
                    mime = "application/pdf"
                encoding = "base64"
            elif isinstance(value, bytes):
                encoding = "binary"
                if not mime and value.startswith(b"%PDF-"):
                    mime = "application/pdf"
            else:
                raise ValidationError(
                    "Use a Base64 field, BSON binary field, or scoped GridFS reference"
                )
        if not isinstance(mime, str) or not _MIME.fullmatch(mime):
            mime = mimetypes.guess_type(str(filename or stem))[0] or "application/octet-stream"
        extension = mimetypes.guess_extension(mime) or ".bin"
        basename = _name(filename, stem.rsplit(".", 1)[-1] + extension)
        return scope, Attachment(
            field, encoding, basename, mime, record_version, value, offset, file_id, direct_string
        )

    def _iter(
        self,
        attachment: Attachment,
        offset: int = 0,
        count: int | None = None,
    ) -> Iterator[bytes]:
        if attachment.file_id is not None:
            try:
                with timeout(5):
                    stream = GridFS(self._db).get(attachment.file_id)
                    stream.seek(offset)
                try:
                    remaining = count if count is not None else stream.length - offset
                    while remaining:
                        with timeout(5):
                            chunk = stream.read(min(CHUNK_BYTES, remaining))
                        if not chunk:
                            raise ConflictError("Attachment changed during download")
                        remaining -= len(chunk)
                        yield chunk
                finally:
                    stream.close()
            except NoFile as exc:
                raise NotFoundError("Attachment not found") from exc
            return
        if isinstance(attachment.inline, bytes):
            end = len(attachment.inline) if count is None else offset + count
            for start in range(offset, end, CHUNK_BYTES):
                yield attachment.inline[start : min(start + CHUNK_BYTES, end)]
            return

        assert isinstance(attachment.inline, str)
        stop = None if count is None else offset + count
        position = 0
        for chunk in _decode_blocks(attachment.inline, attachment.base64_start):
            next_position = position + len(chunk)
            if next_position > offset:
                begin = max(offset - position, 0)
                end_index = len(chunk) if stop is None else max(0, stop - position)
                if end_index > begin:
                    yield chunk[begin:end_index]
            if stop is not None and next_position >= stop:
                break
            position = next_position

    def _info(self, scope: dict[str, Any], attachment: Attachment) -> dict[str, Any]:
        key = self._digest_key(scope, attachment.field, attachment.version, attachment.file_id)
        cached = self._cache.get_json(key)
        if cached is None:
            cached = self._checksum(key, attachment)
        if cached["size"] > self._settings.mcp_attachment_max_bytes:
            raise PayloadTooLargeError("Attachment exceeds the configured file size limit")
        return {**self._identity(attachment), "size": cached["size"], "sha256": cached["sha256"]}

    def _digest_key(
        self,
        scope: dict[str, Any],
        field: str,
        version: int,
        file_id: ObjectId | None = None,
    ) -> str:
        field_key = hashlib.sha256(field.encode()).hexdigest()
        return (
            f"dc:attachment:v2:{self._db.name}:{scope['collection_id']}:{scope['_id']}"
            f":{version}:{field_key}:{file_id or 'inline'}"
        )

    @staticmethod
    def _identity(attachment: Attachment) -> dict[str, Any]:
        return {
            "field": attachment.field,
            "filename": attachment.filename,
            "mime_type": attachment.mime_type,
            "record_version": attachment.version,
            "encoding": attachment.encoding,
        }

    def _checksum(self, key: str, attachment: Attachment) -> dict[str, Any]:
        lock_key = f"{key}:lock"
        try:
            token = self._cache.acquire_lock(lock_key, ttl_seconds=60, raise_on_error=True)
        except (RedisError, ConnectionError, TimeoutError):
            # Process-wide slots still limit work during a Redis outage.
            token = None
        else:
            if token is None:
                raise ServiceUnavailableError(
                    "Attachment checksum is being calculated", retry_after=3
                )
        try:
            cached = self._cache.get_json(key)
            if cached is not None:
                return cached
            digest = hashlib.sha256()
            size = 0
            for chunk in self._iter(attachment):
                size += len(chunk)
                if size > self._settings.mcp_attachment_max_bytes:
                    raise PayloadTooLargeError("Attachment exceeds the configured file size limit")
                digest.update(chunk)
            result: dict[str, Any] = {"size": size, "sha256": digest.hexdigest()}
            if (
                attachment.direct_string
                and isinstance(attachment.inline, str)
                and _UNWRAPPED_BASE64.fullmatch(attachment.inline, attachment.base64_start)
            ):
                result.update(
                    projected_start=attachment.base64_start, identity=self._identity(attachment)
                )
            self._cache.set_json(key, result, ttl_seconds=900)
            return result
        finally:
            if token is not None:
                self._cache.release_lock(lock_key, token)

    def list(self, actor: Actor, cid: str, rid: str, fields: list[str] | None) -> dict[str, Any]:
        meta = self.metadata(actor, cid, rid, attachment_candidates=fields is None)
        version = meta.get("version")
        if fields is None:
            fields = meta["fields"]
        if len(fields) > 16:
            raise ValidationError("Select up to 16 attachment field paths")
        items = []
        for field in dict.fromkeys(fields):
            with self.slot():
                scope, attachment = self._attachment(actor, cid, rid, field, version)
                items.append(self._info(scope, attachment))
        return {"items": items, "record_version": version}

    @staticmethod
    def _window(total: int, offset: int, chunk_size: int) -> tuple[int, dict[str, Any]]:
        if not 1 <= chunk_size <= CHUNK_BYTES or not 0 <= offset <= total:
            raise ValidationError(f"Invalid offset or chunk_size (maximum {CHUNK_BYTES} bytes)")
        actual = min(total - offset, chunk_size)
        end = offset + actual
        return actual, {
            "offset": offset,
            "chunk_size": actual,
            "remaining_bytes": total - end,
            "next_offset": end if end < total else None,
        }

    def attachment_chunk(
        self,
        actor: Actor,
        cid: str,
        rid: str,
        field: str,
        offset: int,
        chunk_size: int,
        version: int | None,
    ) -> dict[str, Any]:
        with self.slot():
            projected = self._projected_chunk(actor, cid, rid, field, offset, chunk_size, version)
            if projected is None:
                scope, attachment = self._attachment(actor, cid, rid, field, version)
                info = self._info(scope, attachment)
                actual, window = self._window(info["size"], offset, chunk_size)
                raw = b"".join(self._iter(attachment, offset, actual)) if actual else b""
            else:
                scope, info, window, raw = projected
                actual = window["chunk_size"]
            if len(raw) != actual:
                raise ConflictError("Attachment changed during download")
            self._log(actor, scope, field, "attachment.chunk", offset, actual)
            return {
                **info,
                **window,
                "chunk_encoding": "base64",
                "content_base64": base64.b64encode(raw).decode("ascii"),
            }

    def _projected_chunk(
        self,
        actor: Actor,
        cid: str,
        rid: str,
        field: str,
        offset: int,
        chunk_size: int,
        version: int | None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], bytes] | None:
        # Cached, unwrapped legacy Base64 can be sliced in MongoDB on quartet boundaries.
        if version is None or "." in field or not isinstance(self._db.records, Collection):
            return None
        col, scope = self._record_scope(actor, cid, rid)
        checked_path(col, field)
        cached = self._cache.get_json(self._digest_key(scope, field, version))
        if cached is None or "projected_start" not in cached:
            return None
        total = cached["size"]
        if total > self._settings.mcp_attachment_max_bytes:
            raise PayloadTooLargeError("Attachment exceeds the configured file size limit")
        actual, window = self._window(total, offset, chunk_size)
        quartet, skip = divmod(offset, 3)
        start = cached["projected_start"] + 4 * quartet
        length = 4 * ((skip + actual + 2) // 3) if actual else 0
        with timeout(5):
            row = next(
                self._db.records.aggregate(
                    [
                        {"$match": {**scope, "version": version}},
                        {
                            "$project": {
                                "chunk": {"$substrBytes": [f"$data.{field}", start, length]},
                            }
                        },
                    ],
                    maxTimeMS=5000,
                ),
                None,
            )
        if row is None:
            current = self._find(scope, {"version": 1})
            if "version" not in current and version == 1:
                return None
            raise ConflictError("Record changed. Request metadata again before resuming.")
        raw = b"".join(_decode_blocks(row["chunk"], 0))[skip : skip + actual]
        info = {**cached["identity"], "size": total, "sha256": cached["sha256"]}
        return scope, info, window, raw

    def field_chunk(
        self,
        actor: Actor,
        cid: str,
        rid: str,
        field: str,
        offset: int,
        chunk_size: int,
        version: int | None,
    ) -> dict[str, Any]:
        with self.slot():
            _, doc, value = self._load(actor, cid, rid, field, version, with_metadata=False)
            fragments: Iterator[str]
            if isinstance(value, str):
                encoding = "utf-8"
                fragments = (
                    value[pos : pos + CHUNK_BYTES] for pos in range(0, len(value), CHUNK_BYTES)
                )
            elif isinstance(value, dict | list):
                encoding = "json-utf-8"
                encoder = json.JSONEncoder(
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                    default=lambda value: to_jsonable_python(
                        value, bytes_mode="base64", fallback=str
                    ),
                )
                fragments = encoder.iterencode(value)
            else:
                raise ValidationError("Field chunks require a text, Base64, or JSON object/array")
            digest = hashlib.sha256()
            selected = bytearray()
            size = 0
            self._window(offset, offset, chunk_size)
            for fragment in fragments:
                block = fragment.encode("utf-8")
                digest.update(block)
                if size + len(block) > offset and size < offset + chunk_size:
                    selected.extend(block[max(offset - size, 0) : offset + chunk_size - size])
                size += len(block)
            _, window = self._window(size, offset, chunk_size)
            return {
                "field": field,
                "record_version": int(doc.get("version") or 1),
                "encoding": encoding,
                "size": size,
                "sha256": digest.hexdigest(),
                **window,
                "chunk_encoding": "base64",
                "content_base64": base64.b64encode(selected).decode("ascii"),
            }

    def download_link(self, actor: Actor, cid: str, rid: str, field: str) -> dict[str, Any]:
        with self.slot():
            scope, attachment = self._attachment(actor, cid, rid, field)
            info = self._info(scope, attachment)
        url = urlsplit(self._settings.mcp_public_url)
        valid_origin = url.scheme == "https" or (
            self._settings.app_env != "production"
            and url.scheme == "http"
            and url.hostname in ("localhost", "127.0.0.1", "::1", "testserver")
        )
        result = {**info, "download_url": None, "expires_in": None}
        if not valid_origin or not actor.is_mcp or not (actor.key_id or actor.expires_at):
            return result
        ttl = self._settings.mcp_download_ttl_seconds
        if actor.expires_at is not None:
            ttl = min(ttl, actor.expires_at - int(time()))
        if ttl <= 0:
            raise AuthenticationError("MCP credential expired")
        secret = secrets.token_urlsafe(32)
        capability = {
            "principal": actor.principal_id,
            "workspace": scope["workspace_id"],
            "collection": cid,
            "record": rid,
            "version": attachment.version,
            "field": field,
            "key_id": actor.key_id,
            "token_id": actor.token_id,
            "grant_id": actor.grant_id,
            "sha256": info["sha256"],
        }
        if self._cache.set_json(self._capability_key(secret), capability, ttl_seconds=ttl):
            root = self._settings.mcp_public_url.rstrip("/")
            self._log(actor, scope, field, "attachment.link_created", 0, info["size"])
            result.update(download_url=f"{root}/download/{secret}", expires_in=ttl)
        return result

    def _capability_key(self, secret: str) -> str:
        digest = hashlib.sha256(secret.encode("ascii")).hexdigest()
        return f"dc:attachment-link:v1:{self._db.name}:{digest}"

    def redeem(self, secret: str) -> tuple[Actor, dict[str, Any], Attachment, dict[str, Any]]:
        if not _CAPABILITY.fullmatch(secret):
            raise NotFoundError("Invalid or expired download link")
        grant = self._cache.get_json(self._capability_key(secret))
        if grant is None:
            raise NotFoundError("Invalid or expired download link")
        wid, cid, rid = grant["workspace"], grant["collection"], grant["record"]
        key_id = grant["key_id"]
        if key_id:
            key = self._keys.get_in_workspace(wid, key_id)
            expires = key.get("expires_at") if key else None
            if (
                key is None
                or key.get("revoked_at")
                or key["principal_id"] != grant["principal"]
                or Scope.RECORDS_READ.value not in key.get("scopes", [])
                or isinstance(expires, datetime)
                and expires.replace(tzinfo=expires.tzinfo or UTC).timestamp() <= time()
                or key.get("allowed_collection_ids") is not None
                and cid not in key["allowed_collection_ids"]
            ):
                raise AuthenticationError("Download credential is no longer authorized")
        if grant["token_id"] and self._db.oauth_revoked_jtis.find_one(
            {"jti": grant["token_id"]},
            {"_id": 1},
        ):
            raise AuthenticationError("Download credential was revoked")
        if grant["grant_id"] and self._db.oauth_grants.find_one(
            {"family_id": grant["grant_id"], "revoked_at": {"$ne": None}},
            {"_id": 1},
        ):
            raise AuthenticationError("MCP connection was revoked")
        actor = Actor(
            grant["principal"],
            PrincipalType.API_KEY if key_id else PrincipalType.OAUTH_CLIENT,
            scopes=frozenset({Scope.RECORDS_READ}),
            workspace_id=wid,
            key_id=key_id,
            allowed_collection_ids=frozenset({cid}),
            is_mcp=True,
        )
        scope, attachment = self._attachment(actor, cid, rid, grant["field"], grant["version"])
        info = self._info(scope, attachment)
        if info["sha256"] != grant["sha256"]:
            raise ConflictError("Attachment changed. Request a new download link.")
        return actor, scope, attachment, info

    def stream(
        self,
        actor: Actor,
        scope: dict[str, Any],
        attachment: Attachment,
        offset: int,
        count: int,
    ) -> Iterator[bytes]:
        self._log(actor, scope, attachment.field, "attachment.download", offset, count)
        return self._iter(attachment, offset, count)

    def _log(
        self,
        actor: Actor,
        scope: dict[str, Any],
        field: str,
        action: str,
        offset: int,
        size: int,
    ) -> None:
        self._audit.record(
            tenant=scope["workspace_id"],
            actor_id=actor.principal_id,
            action=action,
            target=f"record:{scope['_id']}",
            decision="allow",
            metadata={
                "collection_id": scope["collection_id"],
                "field": field,
                "offset": offset,
                "bytes": size,
            },
        )
