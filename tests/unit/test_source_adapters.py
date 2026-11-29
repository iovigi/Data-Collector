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
