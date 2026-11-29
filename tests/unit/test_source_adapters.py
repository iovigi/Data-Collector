from __future__ import annotations

from typing import Any

import httpx
import pytest
from data_collector.domain.data_sources import GoogleDriveSource
from data_collector.domain.exceptions import PayloadTooLargeError
from data_collector.infrastructure.source_adapters import build_source_adapter


def test_google_drive_streams_uploaded_file_with_read_only_credentials(monkeypatch) -> None:
    service_account = pytest.importorskip("google.oauth2.service_account")
    monkeypatch.setenv("TEST_DRIVE_CREDENTIALS", '{"client_email":"example@example.test"}')
    called: dict[str, Any] = {}

    class Credentials:
        token = "synthetic-token"

        @staticmethod
        def refresh(request: Any) -> None:
            called["refresh"] = callable(request)

    def credentials(info: dict, scopes: list[str]) -> Credentials:
        assert info["client_email"] == "example@example.test"
        assert scopes == ["https://www.googleapis.com/auth/drive.readonly"]
        return Credentials()

    def stream(method: str, url: str, **kwargs: Any) -> httpx.Response:
        assert method == "GET"
        assert url == "https://www.googleapis.com/drive/v3/files/test-upload"
        assert kwargs["params"]["alt"] == "media"
        assert kwargs["headers"]["Authorization"] == "Bearer synthetic-token"
        return httpx.Response(
            200,
            content=b'[{"name":"one"},{"name":"two"}]',
            request=httpx.Request(method, url),
        )

    monkeypatch.setattr(service_account.Credentials, "from_service_account_info", credentials)
    from contextlib import closing

    monkeypatch.setattr(httpx, "stream", lambda *args, **kwargs: closing(stream(*args, **kwargs)))
    source = GoogleDriveSource(
        kind="google_drive",
        workspace_id="0123456789abcdef01234567",
        name="Test Drive",
        format="json",
        credentials_env="TEST_DRIVE_CREDENTIALS",
        file_id="test-upload",
    )
    adapter = build_source_adapter(source, file_root="", max_file_bytes=1024)
    assert adapter.read_page(position=None, limit=1).rows == [{"name": "one"}]
    assert called["refresh"]
    small_adapter = build_source_adapter(source, file_root="", max_file_bytes=8)
    with pytest.raises(PayloadTooLargeError):
        small_adapter.read_page(position=None, limit=1)


def test_azure_file_creation_requires_an_absent_blob(monkeypatch) -> None:
    from contextlib import nullcontext

    azure = pytest.importorskip("azure.storage.blob")
    from data_collector.domain.data_sources import AzureBlobSource
    from data_collector.infrastructure.provider_files import create_file

    seen = []

    class Client:
        def upload_blob(self, content, **kwargs):
            seen.append((content, kwargs))

    def connect(secret, container, blob, **kwargs):
        assert secret == "synthetic"
        assert container == "reports"
        assert blob == "daily.csv"
        return nullcontext(Client())

    monkeypatch.setenv("AZ_SYNTHETIC", "synthetic")
    monkeypatch.setattr(azure.BlobClient, "from_connection_string", connect)
    source = AzureBlobSource(
        kind="azure_blob",
        workspace_id="0123456789abcdef01234567",
        name="Azure",
        format="csv",
        connection_env="AZ_SYNTHETIC",
        container="reports",
        blob="daily.csv",
        writable=True,
    )
    assert create_file(source, "", None, b"header\nrow") == "daily.csv"
    assert seen == [(b"header\nrow", {"overwrite": False, "timeout": 5})]


def test_drive_file_creation_targets_the_configured_folder(monkeypatch) -> None:
    from data_collector.infrastructure import provider_files

    monkeypatch.setattr(provider_files, "google_token", lambda source, write: "synthetic-token")

    def post(url: str, **kwargs: Any) -> httpx.Response:
        assert url == "https://www.googleapis.com/upload/drive/v3/files"
        assert kwargs["params"]["supportsAllDrives"] == "true"
        assert kwargs["headers"]["Authorization"] == "Bearer synthetic-token"
        assert b'"parents": ["folder-id"]' in kwargs["content"]
        assert b"header\nrow" in kwargs["content"]
        return httpx.Response(200, json={"id": "new-file"}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    source = GoogleDriveSource(
        kind="google_drive",
        workspace_id="0123456789abcdef01234567",
        name="Drive",
        format="csv",
        credentials_env="DRIVE_SYNTHETIC",
        folder_id="folder-id",
    )
    assert provider_files.create_file(source, "", "daily.csv", b"header\nrow") == "new-file"
