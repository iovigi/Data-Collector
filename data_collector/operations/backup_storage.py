"""Storage transports for complete backup bundles."""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Protocol
from urllib.parse import urlsplit

from data_collector.operations.backup_policy import BackupPolicy

_CHUNK = 8 * 1024 * 1024


class BackupStorage(Protocol):
    def upload(self, path: Path, name: str) -> None: ...
    def objects(self, prefix: str) -> Iterator[tuple[str, str]]: ...
    def delete(self, key: str) -> None: ...


class LocalBackupStorage:
    def __init__(self, path: Path) -> None:
        self._dir = path
        self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    def upload(self, path: Path, name: str) -> None:
        with NamedTemporaryFile(dir=self._dir, prefix=".dc-", delete=False) as handle:
            staged = Path(handle.name)
            try:
                with path.open("rb") as source:
                    shutil.copyfileobj(source, handle)
                handle.flush()
                os.fsync(handle.fileno())
                handle.close()
                staged.replace(self._dir / name)
            finally:
                handle.close()
                staged.unlink(missing_ok=True)

    def objects(self, prefix: str) -> Iterator[tuple[str, str]]:
        for path in self._dir.iterdir():
            if path.name.startswith(prefix) and path.is_file() and not path.is_symlink():
                yield path.name, path.name

    def delete(self, key: str) -> None:
        (self._dir / key).unlink(missing_ok=True)


class AzureBackupStorage:
    def __init__(self, policy: BackupPolicy) -> None:
        from azure.storage.blob import BlobServiceClient

        self._prefix = policy.azure_prefix.strip("/")
        if self._prefix:
            self._prefix += "/"
        service = BlobServiceClient.from_connection_string(
            os.environ["BACKUP_AZURE_CONNECTION_STRING"]
        )
        self._container = service.get_container_client(policy.azure_container)

    def upload(self, path: Path, name: str) -> None:
        with path.open("rb") as source:
            self._container.upload_blob(self._prefix + name, source, overwrite=False)

    def objects(self, prefix: str) -> Iterator[tuple[str, str]]:
        for item in self._container.list_blobs(name_starts_with=self._prefix + prefix):
            yield item.name.removeprefix(self._prefix), item.name

    def delete(self, key: str) -> None:
        self._container.delete_blob(key)


class DriveBackupStorage:
    _API = "https://www.googleapis.com/drive/v3/files"
    _UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"

    def __init__(self, policy: BackupPolicy) -> None:
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2.service_account import Credentials

        self._folder = policy.drive_folder_id
        credential = Credentials.from_service_account_file(
            os.environ["BACKUP_GOOGLE_SERVICE_ACCOUNT_FILE"],
            scopes=["https://www.googleapis.com/auth/drive"],
        )
        self._session = AuthorizedSession(credential)
        with self._session.get(
            f"{self._API}/{self._folder}",
            params={"fields": "driveId,mimeType,trashed", "supportsAllDrives": "true"},
            timeout=30,
        ) as response:
            response.raise_for_status()
            folder = response.json()
        if (
            folder.get("mimeType") != "application/vnd.google-apps.folder"
            or folder.get("trashed")
            or not folder.get("driveId")
        ):
            raise RuntimeError("Google Drive backups require a folder in a Shared Drive")
        self._drive = folder["driveId"]

    def upload(self, path: Path, name: str) -> None:
        size = path.stat().st_size
        with self._session.post(
            self._UPLOAD,
            params={"uploadType": "resumable", "supportsAllDrives": "true"},
            json={"name": name, "parents": [self._folder]},
            headers={
                "X-Upload-Content-Type": "application/octet-stream",
                "X-Upload-Content-Length": str(size),
            },
            timeout=30,
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            location = response.headers["Location"]
        url = urlsplit(location)
        if url.scheme != "https" or url.netloc != "www.googleapis.com":
            raise RuntimeError("Unexpected Google Drive upload destination")

        offset = 0
        with path.open("rb") as source:
            while chunk := source.read(_CHUNK):
                end = offset + len(chunk) - 1
                with self._session.put(
                    location,
                    data=chunk,
                    timeout=120,
                    allow_redirects=False,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Range": f"bytes {offset}-{end}/{size}",
                    },
                ) as response:
                    response.raise_for_status()
                    if end + 1 == size:
                        if response.status_code not in (200, 201):
                            raise RuntimeError("Google Drive did not complete the upload")
                    elif (
                        response.status_code != 308
                        or response.headers.get("Range") != f"bytes=0-{end}"
                    ):
                        raise RuntimeError("Google Drive did not acknowledge a complete chunk")
                offset = end + 1

    def objects(self, prefix: str) -> Iterator[tuple[str, str]]:
        params: dict[str, Any] = {
            "q": f"'{self._folder}' in parents and trashed = false and name contains '{prefix}'",
            "fields": "nextPageToken,files(id,name)",
            "pageSize": 1000,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "corpora": "drive",
            "driveId": self._drive,
        }
        while True:
            with self._session.get(self._API, params=params, timeout=30) as response:
                response.raise_for_status()
                page = response.json()
            for item in page.get("files", []):
                yield item["name"], item["id"]
            if "nextPageToken" not in page:
                break
            params["pageToken"] = page["nextPageToken"]

    def delete(self, key: str) -> None:
        with self._session.delete(
            self._API + "/" + key,
            params={"supportsAllDrives": "true"},
            timeout=30,
        ) as response:
            response.raise_for_status()


def build_backup_storage(policy: BackupPolicy, fallback_path: Path) -> BackupStorage:
    if policy.provider == "azure_blob":
        return AzureBackupStorage(policy)
    if policy.provider == "google_drive":
        return DriveBackupStorage(policy)
    return LocalBackupStorage(Path(policy.local_path) if policy.local_path else fallback_path)
