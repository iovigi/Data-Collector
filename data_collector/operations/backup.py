"""Create complete, portable backups and enforce retention after publication."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from data_collector.config import Settings
from data_collector.domain.exceptions import ValidationError
from data_collector.operations.backup_policy import BackupPolicy
from data_collector.operations.backup_storage import build_backup_storage

_MAGIC = b"DCBACKUP\x01"
_BLOCK = 1024 * 1024
_TIMESTAMP = "%Y%m%dT%H%M%S%fZ"


def _key(*, required: bool) -> bytes | None:
    raw = os.getenv("BACKUP_ENCRYPTION_KEY", "").strip()
    if not raw and not required:
        return None
    try:
        key = base64.b64decode(raw, altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        key = b""
    if len(key) != 32:
        raise ValidationError("Set BACKUP_ENCRYPTION_KEY to a base64-encoded 32-byte key")
    return key


def _encrypt(source: Path, destination: Path, key: bytes) -> None:
    nonce = os.urandom(12)
    header = _MAGIC + nonce
    cipher = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    cipher.authenticate_additional_data(header)
    with source.open("rb") as reader, destination.open("wb") as writer:
        writer.write(header)
        while chunk := reader.read(_BLOCK):
            writer.write(cipher.update(chunk))
        writer.write(cipher.finalize())
        writer.write(cipher.tag)


def decrypt_backup(source: Path, destination: Path) -> None:
    """Verify the authentication tag before publishing the ZIP to the requested path."""
    key = _key(required=True)
    assert key is not None
    if destination.exists():
        raise ValidationError("Restore output already exists")
    with source.open("rb") as reader:
        header = reader.read(len(_MAGIC) + 12)
        remaining = source.stat().st_size - len(header) - 16
        if not header.startswith(_MAGIC) or remaining < 0:
            raise ValidationError("Invalid encrypted backup header")
        reader.seek(-16, os.SEEK_END)
        cipher = Cipher(
            algorithms.AES(key), modes.GCM(header[len(_MAGIC) :], reader.read(16))
        ).decryptor()
        cipher.authenticate_additional_data(header)
        reader.seek(len(header))
        with NamedTemporaryFile(dir=destination.parent, delete=False) as writer:
            temporary = Path(writer.name)
            try:
                while remaining:
                    chunk = reader.read(min(_BLOCK, remaining))
                    if not chunk:
                        raise ValidationError("Encrypted backup is incomplete")
                    remaining -= len(chunk)
                    writer.write(cipher.update(chunk))
                writer.write(cipher.finalize())
                writer.close()
                os.link(temporary, destination)  # Atomic, and refuses to replace an existing file.
            finally:
                writer.close()
                temporary.unlink(missing_ok=True)


def _bundle(
    settings: Settings,
    stage: Path,
    *,
    mongodump: str,
    mongo_uri: str,
    database: str,
    env_file: Path | None,
) -> Path:
    config = stage / "mongo.json"
    config.write_text(json.dumps({"uri": mongo_uri}), encoding="utf-8")
    dump = stage / "db.archive.gz"
    result = subprocess.run(  # noqa: S603 - fixed arguments and a trusted operator-provided executable
        [mongodump, "--config", str(config), "--db", database, "--gzip", f"--archive={dump}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode or not dump.is_file():
        raise RuntimeError(f"mongodump failed (exit {result.returncode})")

    archive = stage / "bundle.zip"
    artifacts = Path(settings.storage_dir).resolve()
    registry = Path(settings.source_config_db or artifacts / ".data-sources.sqlite").resolve()
    with ZipFile(archive, "w", compression=ZIP_DEFLATED) as bundle:
        bundle.write(dump, "db.archive.gz", compress_type=0)
        if env_file is not None:
            bundle.write(env_file, "secrets/datacollector.env")
        if registry.is_file():
            snapshot = stage / "source-settings.sqlite"
            previous = sqlite3.connect(registry.as_uri() + "?mode=ro", uri=True, timeout=30)
            copied = sqlite3.connect(snapshot)
            try:
                previous.backup(copied)
            finally:
                copied.close()
                previous.close()
            bundle.write(snapshot, "source-settings.sqlite")
        for root, dirs, filenames in os.walk(artifacts):
            dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
            for filename in filenames:
                path = Path(root) / filename
                if path.is_symlink() or not path.is_file():
                    continue
                if path in {registry, Path(str(registry) + "-wal"), Path(str(registry) + "-shm")}:
                    continue
                try:
                    bundle.write(path, "artifacts/" + path.relative_to(artifacts).as_posix())
                except FileNotFoundError:
                    # An expiring artifact may be removed by the worker during the snapshot.
                    if path.exists():
                        raise
    return archive


def run_backup(
    settings: Settings,
    policy: BackupPolicy,
    namespace: str,
    *,
    fallback_path: Path,
    mongodump: str,
    mongo_uri: str,
    database: str,
    env_file: Path | None,
) -> tuple[str, int]:
    key = _key(required=policy.provider != "local")
    destination = Path(policy.local_path) if policy.local_path else fallback_path
    if policy.provider == "local":
        roots = [Path(settings.storage_dir).resolve()]
        if settings.web_dist_dir:
            roots.append(Path(settings.web_dist_dir).resolve())
        if any(destination.resolve().is_relative_to(root) for root in roots):
            raise ValidationError("Choose a backup directory outside artifacts and the web root")

    storage = build_backup_storage(policy, fallback_path)
    now = datetime.now(UTC)
    prefix = f"dc-backup-{namespace}-"
    name = f"{prefix}{now.strftime(_TIMESTAMP)}.zip"
    with TemporaryDirectory(prefix="dc-backup-") as work:
        stage = Path(work)
        bundle = _bundle(
            settings,
            stage,
            mongodump=mongodump,
            mongo_uri=mongo_uri,
            database=database,
            env_file=env_file,
        )
        if key is not None:
            encrypted = stage / "encrypted.backup"
            _encrypt(bundle, encrypted, key)
            bundle = encrypted
            name += ".enc"
        storage.upload(bundle, name)

    cutoff = now - timedelta(days=policy.retention_days)
    pattern = re.compile(re.escape(prefix) + r"(\d{8}T\d{12}Z)\.zip(?:\.enc)?\Z")
    expired = []
    for object_name, object_key in storage.objects(prefix):
        match = pattern.fullmatch(object_name)
        if match and datetime.strptime(match[1], _TIMESTAMP).replace(tzinfo=UTC) < cutoff:
            expired.append(object_key)
    for object_key in expired:
        storage.delete(object_key)
    return name, len(expired)
