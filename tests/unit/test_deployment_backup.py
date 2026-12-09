from __future__ import annotations

import base64
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import MagicMock
from zipfile import ZipFile

import pytest
from cryptography.exceptions import InvalidTag
from data_collector.config import Settings
from data_collector.operations.backup import decrypt_backup, run_backup
from data_collector.operations.backup_policy import BackupPolicy
from data_collector.operations.backup_storage import AzureBackupStorage, DriveBackupStorage


def test_backup_bundle_retention_and_integrity(tmp_path, monkeypatch):
    namespace = "a" * 32
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "report.csv").write_text("data")
    registry = artifacts / ".data-sources.sqlite"
    with sqlite3.connect(registry) as connection:
        connection.execute("CREATE TABLE example (name TEXT)")
        connection.execute("INSERT INTO example VALUES ('connection')")
    env_file = tmp_path / "deployment.env"
    env_file.write_text("EXAMPLE=value")
    destination = tmp_path / "backups"
    destination.mkdir()
    old = (datetime.now(UTC) - timedelta(days=3)).strftime("%Y%m%dT%H%M%S%fZ")
    expired = destination / f"dc-backup-{namespace}-{old}.zip.enc"
    expired.write_text("obsolete")
    unrelated = destination / f"dc-backup-{'b' * 32}-{old}.zip.enc"
    unrelated.write_text("keep")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", base64.urlsafe_b64encode(b"k" * 32).decode())

    def mongodump(args, **kwargs):
        config = Path(args[2])
        assert config.read_text() == '{"uri": "mongodb://localhost/test"}'
        Path(args[-1].removeprefix("--archive=")).write_bytes(b"database")
        return CompletedProcess(args, 0)

    monkeypatch.setattr("data_collector.operations.backup.subprocess.run", mongodump)
    name, removed = run_backup(
        Settings(storage_dir=str(artifacts)),
        BackupPolicy(retention_days=2, local_path=str(destination)),
        namespace,
        fallback_path=tmp_path / "unused",
        mongodump="mongodump", mongo_uri="mongodb://localhost/test", database="test",
        env_file=env_file,
    )
    assert removed == 1
    assert not expired.exists() and unrelated.exists()
    assert name.endswith(".zip.enc")
    decrypted = tmp_path / "restore.zip"
    decrypt_backup(destination / name, decrypted)
    with ZipFile(decrypted) as bundle:
        assert bundle.read("db.archive.gz") == b"database"
        assert bundle.read("artifacts/report.csv") == b"data"
        assert bundle.read("secrets/datacollector.env") == b"EXAMPLE=value"
        assert "source-settings.sqlite" in bundle.namelist()

    corrupted = tmp_path / "corrupted.enc"
    encoded = (destination / name).read_bytes()
    corrupted.write_bytes(encoded[:-1] + bytes([encoded[-1] ^ 1]))
    with pytest.raises(InvalidTag):
        decrypt_backup(corrupted, tmp_path / "invalid.zip")
    assert not (tmp_path / "invalid.zip").exists()


def test_failed_upload_does_not_prune(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", base64.urlsafe_b64encode(b"k" * 32).decode())

    class FailedStorage:
        def upload(self, path, name):
            assert path.read_bytes().startswith(b"DCBACKUP")
            assert name.endswith(".enc")
            raise RuntimeError("offline")

        def objects(self, prefix):
            pytest.fail("Retention ran after a failed upload")

    def mongodump(args, **kwargs):
        Path(args[-1].removeprefix("--archive=")).write_bytes(b"database")
        return CompletedProcess(args, 0)

    monkeypatch.setattr("data_collector.operations.backup.subprocess.run", mongodump)
    monkeypatch.setattr(
        "data_collector.operations.backup.build_backup_storage", lambda *args: FailedStorage()
    )
    with pytest.raises(RuntimeError, match="offline"):
        run_backup(
            Settings(storage_dir=str(tmp_path / "artifacts")),
            BackupPolicy(provider="google_drive", drive_folder_id="folder"),
            "a" * 32, fallback_path=tmp_path,
            mongodump="mongodump", mongo_uri="mongodb://localhost/test", database="test",
            env_file=None,
        )


def test_azure_backup_transport_streams_to_configured_prefix(tmp_path, monkeypatch):
    blob = pytest.importorskip("azure.storage.blob")
    container = MagicMock()
    service = MagicMock()
    service.get_container_client.return_value = container
    monkeypatch.setattr(blob.BlobServiceClient, "from_connection_string", lambda _: service)
    monkeypatch.setenv("BACKUP_AZURE_CONNECTION_STRING", "test")
    storage = AzureBackupStorage(BackupPolicy(provider="azure_blob", azure_container="backups"))
    path = tmp_path / "bundle.zip.enc"
    path.write_bytes(b"encrypted")

    def upload(name, stream, *, overwrite):
        assert name == "backups/bundle.zip.enc" and overwrite is False
        assert stream.read() == b"encrypted"

    container.upload_blob.side_effect = upload
    container.list_blobs.return_value = [type("Blob", (), {"name": "backups/old.zip.enc"})()]
    storage.upload(path, path.name)
    assert list(storage.objects("old")) == [("old.zip.enc", "backups/old.zip.enc")]
    container.list_blobs.assert_called_once_with(name_starts_with="backups/old")
    storage.delete("backups/old.zip.enc")
    container.delete_blob.assert_called_once_with("backups/old.zip.enc")


def test_drive_backup_transport_resumable_upload_and_retention_listing(tmp_path, monkeypatch):
    transport = pytest.importorskip("google.auth.transport.requests")
    account = pytest.importorskip("google.oauth2.service_account")
    session = MagicMock()
    monkeypatch.setattr(transport, "AuthorizedSession", lambda _: session)
    monkeypatch.setattr(account.Credentials, "from_service_account_file", lambda *a, **k: None)
    monkeypatch.setenv("BACKUP_GOOGLE_SERVICE_ACCOUNT_FILE", "credentials.json")
    monkeypatch.setattr("data_collector.operations.backup_storage._CHUNK", 4)

    def response(status=200, *, headers=None, payload=None):
        context = MagicMock()
        reply = context.__enter__.return_value
        reply.status_code = status
        reply.headers = headers or {}
        reply.json.return_value = payload
        return context

    session.get.side_effect = [
        response(payload={"driveId": "drive", "mimeType": "application/vnd.google-apps.folder"}),
        response(payload={"files": [{"id": "1", "name": "old.zip.enc"}], "nextPageToken": "next"}),
        response(payload={"files": [{"id": "2", "name": "older.zip.enc"}]}),
    ]
    session.post.return_value = response(headers={"Location": "https://www.googleapis.com/upload"})
    session.put.side_effect = [response(308, headers={"Range": "bytes=0-3"}), response(201)]
    policy = BackupPolicy(provider="google_drive", drive_folder_id="folder")
    storage = DriveBackupStorage(policy)
    path = tmp_path / "bundle.zip.enc"
    path.write_bytes(b"abcdef")
    storage.upload(path, path.name)
    assert [call.kwargs["data"] for call in session.put.call_args_list] == [b"abcd", b"ef"]
    assert [call.kwargs["headers"]["Content-Range"] for call in session.put.call_args_list] == [
        "bytes 0-3/6", "bytes 4-5/6",
    ]
    assert list(storage.objects("old")) == [("old.zip.enc", "1"), ("older.zip.enc", "2")]
    assert session.get.call_args.kwargs["params"]["pageToken"] == "next"
    storage.delete("1")
    assert session.delete.call_args.args[0].endswith("/1")
