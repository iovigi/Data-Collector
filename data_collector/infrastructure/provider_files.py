"""Bounded reads and create-only writes for configured file providers."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from uuid import uuid4

import httpx

from data_collector.domain.data_sources import (
    AzureBlobSource,
    ConfiguredSource,
    GoogleDriveSource,
    LocalFileSource,
)
from data_collector.domain.exceptions import (
    AuthorizationError,
    ConflictError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from data_collector.infrastructure.source_adapters import (
    _azure_blob,
    _credential,
    _google_drive,
    _local_file,
    google_token,
)

MAX_FILE_BYTES = 524_288


def can_read_file(source: ConfiguredSource) -> bool:
    return isinstance(source, (AzureBlobSource, LocalFileSource)) or (
        isinstance(source, GoogleDriveSource) and bool(source.file_id)
    )


def can_create_file(source: ConfiguredSource) -> bool:
    return (isinstance(source, (AzureBlobSource, LocalFileSource)) and source.writable) or (
        isinstance(source, GoogleDriveSource) and bool(source.folder_id)
    )


def read_file(source: ConfiguredSource, root: str, limit: int) -> bytes:
    if isinstance(source, LocalFileSource):
        content = _local_file(source, root, limit)
    elif isinstance(source, AzureBlobSource):
        content = _azure_blob(source, limit)
    elif isinstance(source, GoogleDriveSource):
        content = _google_drive(source, limit)
    else:
        raise ValidationError("Select a file source")
    if len(content) > limit:
        raise PayloadTooLargeError("The file exceeds the requested size limit")
    return content


def create_file(source: ConfiguredSource, root: str, name: str | None, content: bytes) -> str:
    if not can_create_file(source):
        raise AuthorizationError("File creation is disabled on this source")
    if len(content) > MAX_FILE_BYTES:
        raise PayloadTooLargeError("The file exceeds the upload size limit")
    if isinstance(source, LocalFileSource):
        root_path = Path(root).resolve()
        path = root_path / source.path
        if (
            not root
            or Path(source.path).is_absolute()
            or not path.resolve().is_relative_to(root_path)
        ):
            raise ValidationError("File path is outside the configured root")
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary, path)
        except FileExistsError as exc:
            raise ConflictError("The configured file already exists") from exc
        except OSError as exc:
            raise ServiceUnavailableError("Could not create the configured local file") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return path.name
    if isinstance(source, AzureBlobSource):
        try:
            from azure.core.exceptions import AzureError, ResourceExistsError
            from azure.storage.blob import BlobClient
        except ImportError as exc:
            raise ServiceUnavailableError("Install the optional source connectors") from exc
        try:
            with BlobClient.from_connection_string(
                _credential(source.connection_env),
                source.container,
                source.blob,
                connection_timeout=5,
                read_timeout=5,
                retry_total=0,
            ) as client:
                client.upload_blob(content, overwrite=False, timeout=5)
        except ResourceExistsError as exc:
            raise ConflictError("The configured blob already exists") from exc
        except AzureError as exc:
            raise ServiceUnavailableError("Could not create the configured Azure blob") from exc
        return source.blob
    if isinstance(source, GoogleDriveSource):
        if not name or not re.fullmatch(r"[\w .-]{1,120}", name) or name in {".", ".."}:
            raise ValidationError("Supply a valid Drive filename")
        boundary = uuid4().hex
        metadata = json.dumps({"name": name, "parents": [source.folder_id]}).encode()
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode()
            + metadata
            + f"\r\n--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n".encode()
            + content
            + f"\r\n--{boundary}--\r\n".encode()
        )
        token = google_token(source, write=True)
        try:
            response = httpx.post(
                "https://www.googleapis.com/upload/drive/v3/files",
                params={"uploadType": "multipart", "supportsAllDrives": "true", "fields": "id"},
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": f"multipart/related; boundary={boundary}",
                },
                content=body,
                timeout=8,
            )
            response.raise_for_status()
            file_id = response.json()["id"]
            if not isinstance(file_id, str):
                raise ValueError
            return file_id
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise ServiceUnavailableError("Could not create the Drive file") from exc
    raise ValidationError("Select a file destination")
