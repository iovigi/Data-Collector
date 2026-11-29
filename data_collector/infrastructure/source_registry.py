"""Persistent source configuration shared by API processes and workers."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from cryptography.fernet import Fernet, InvalidToken
from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticError

from data_collector.config import Settings
from data_collector.domain.data_sources import ConfiguredSource, SourceId
from data_collector.domain.exceptions import ServiceUnavailableError, ValidationError

_CREDENTIAL_PREFIX = "__dc_registry_"
_secrets: ContextVar[dict[str, str] | None] = ContextVar("dc_connection_secrets", default=None)
_source_adapter = TypeAdapter(ConfiguredSource)
_source_id = TypeAdapter(SourceId)
_FIELDS = {
    "local_file": (),
    "azure_blob": ("connection_env",),
    "google_drive": ("credentials_env",),
    "postgresql": ("dsn_env", "write_dsn_env", "admin_dsn_env"),
    "mysql": ("dsn_env", "write_dsn_env", "admin_dsn_env"),
    "sqlserver": ("dsn_env", "write_dsn_env", "admin_dsn_env"),
    "mongodb": ("uri_env", "write_uri_env"),
}


def resolve_credential(name: str) -> str | None:
    if name.startswith(_CREDENTIAL_PREFIX):
        return (_secrets.get() or {}).get(name)
    return os.environ.get(name)


class SourceRegistry:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.path = Path(
            settings.source_config_db or Path(settings.storage_dir) / ".data-sources.sqlite"
        )
        material = settings.source_config_key or settings.jwt_secret_key
        digest = hashlib.sha256(("dc-source-config:" + material).encode()).digest()
        self._cipher = Fernet(base64.urlsafe_b64encode(digest))

    @contextmanager
    def _open(self, write: bool = False) -> Iterator[sqlite3.Connection | None]:
        if not write and not self.path.exists():
            yield None
            return
        connection = None
        try:
            if write:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
                os.close(fd)
            connection = sqlite3.connect(self.path, timeout=5)
            with connection:
                if write:
                    connection.execute(
                        "CREATE TABLE IF NOT EXISTS source_config (workspace TEXT, id TEXT, "
                        "definition TEXT NOT NULL, secret BLOB NOT NULL, PRIMARY KEY(workspace,id))"
                    )
                yield connection
        except (sqlite3.Error, OSError) as exc:
            raise ServiceUnavailableError("The local source settings store is unavailable") from exc
        finally:
            if connection is not None:
                connection.close()

    def _rows(self, workspace: str) -> list[tuple[str, str, bytes]]:
        with self._open() as connection:
            if connection is None:
                return []
            # A concurrent first writer may have created the file before committing the table.
            ready = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'source_config'"
            ).fetchone()
            if not ready:
                return []
            return list(
                connection.execute(
                    "SELECT id, definition, secret FROM source_config WHERE workspace = ?",
                    (workspace,),
                )
            )

    def entries(self, workspace: str) -> dict[str, ConfiguredSource]:
        defaults = {
            sid: source
            for sid, source in self.settings.collection_sources.items()
            if source.workspace_id == workspace
        }
        for sid, definition, _ in self._rows(workspace):
            defaults[sid] = _source_adapter.validate_json(definition)
        return defaults

    def get(self, workspace: str, source_id: str) -> ConfiguredSource | None:
        return self.entries(workspace).get(source_id)

    def _decrypt(self, value: bytes) -> dict[str, str]:
        try:
            return dict(json.loads(self._cipher.decrypt(value)))
        except (InvalidToken, ValueError) as exc:
            raise ServiceUnavailableError(
                "The source settings encryption key could not open the data"
            ) from exc

    def _store(
        self,
        workspace: str,
        source_id: str,
        definition: str,
        secret: dict[str, str],
        *,
        replace_existing: bool = True,
    ) -> None:
        with self._open(write=True) as connection:
            assert connection is not None
            connection.execute(
                "INSERT INTO source_config VALUES (?, ?, ?, ?) ON CONFLICT(workspace,id) "
                "DO UPDATE SET definition=excluded.definition, secret=excluded.secret WHERE ?",
                (
                    workspace,
                    source_id,
                    definition,
                    self._cipher.encrypt(json.dumps(secret).encode()),
                    replace_existing,
                ),
            )

    def save(
        self,
        workspace: str,
        source_id: str,
        definition: dict[str, Any],
        credentials: dict[str, str],
    ) -> ConfiguredSource:
        kind = definition.get("kind")
        if not isinstance(kind, str) or kind not in _FIELDS:
            raise ValidationError("Select a supported connection type")
        fields = _FIELDS[kind]
        if credentials.keys() - set(fields) or len(credentials) > 3:
            raise ValidationError("Unexpected credentials for this connection type")
        if any(len(value) > 16000 for value in credentials.values()):
            raise ValidationError("The connection credentials are too large")
        prior_row = next((row for row in self._rows(workspace) if row[0] == source_id), None)
        previous = json.loads(prior_row[1]) if prior_row else {}
        stored = self._decrypt(prior_row[2]) if prior_row and previous.get("kind") == kind else {}
        values: dict[str, str] = {}
        try:
            _source_id.validate_python(source_id)
            incoming = dict(definition, workspace_id=workspace)
            revision = secrets.token_hex(8)
            for field in fields:
                incoming.pop(field, None)
                alias = previous.get(field)
                if field in credentials and credentials[field]:
                    alias = _CREDENTIAL_PREFIX + revision + "_" + field
                    values[alias] = credentials[field]
                    incoming[field] = alias
                elif field not in credentials and alias in stored:
                    values[alias] = stored[alias]
                    incoming[field] = alias
            source = _source_adapter.validate_python(incoming)
        except PydanticError:
            raise ValidationError("Check the source properties and required credentials") from None
        if kind == "local_file":
            self._validate_local(workspace, str(incoming["path"]))
        for secret in values.values():
            self.validate_credential(kind, secret)
        self._store(workspace, source_id, source.model_dump_json(), values)
        return source

    def delete(self, workspace: str, source_id: str) -> None:
        if self.path.exists():
            with self._open(write=True) as connection:
                assert connection is not None
                connection.execute(
                    "DELETE FROM source_config WHERE workspace = ? AND id = ?",
                    (workspace, source_id),
                )

    @contextmanager
    def activate(
        self, workspace: str, source_id: str, definition: ConfiguredSource
    ) -> Iterator[None]:
        # Bind secrets to this operation without changing the process environment.
        selected = next((row for row in self._rows(workspace) if row[0] == source_id), None)
        values = self._decrypt(selected[2]) if selected else {}
        if selected:
            if _source_adapter.validate_json(selected[1]) != definition:
                raise ValidationError(
                    "The source configuration changed. Retry with the current settings."
                )
            config = json.loads(selected[1])
            kind = config["kind"]
            if kind == "local_file":
                self._validate_local(workspace, config["path"])
            for credential in values.values():
                self.validate_credential(kind, credential)
        token = _secrets.set(values)
        try:
            yield
        finally:
            _secrets.reset(token)

    def _validate_local(self, workspace: str, value: str) -> None:
        root_value = self.settings.collection_source_file_root
        relative = Path(value)
        if not root_value or not Path(root_value).is_absolute() or relative.is_absolute():
            raise ValidationError(
                "Configure the shared file root and use a relative workspace path"
            )
        root = Path(root_value).resolve()
        expected = root / workspace
        if expected.resolve() != expected or not (root / relative).resolve().is_relative_to(
            expected
        ):
            raise ValidationError(f"Use a file under the {workspace}/ workspace directory")

    def _allow_host(self, host: str | None) -> None:
        if not host or host.lower().rstrip(".") not in {
            name.lower().rstrip(".") for name in self.settings.source_connection_hosts
        }:
            raise ValidationError("Connection host is outside the deployment allowlist")

    def validate_credential(self, kind: str, raw: str) -> None:
        try:
            if kind in {"postgresql", "mongodb"}:
                url = urlsplit(raw)
                self._allow_host(url.hostname)
                query = parse_qs(url.query, keep_blank_values=True)
                expected = "postgresql" if kind == "postgresql" else "mongodb"
                if url.scheme != expected or not url.hostname or "," in url.netloc or url.fragment:
                    raise ValueError
                allowed = (
                    {"sslmode"}
                    if kind == "postgresql"
                    else {
                        "tls",
                        "authSource",
                        "replicaSet",
                        "directConnection",
                    }
                )
                if query.keys() - allowed or (
                    kind == "mongodb" and query.get("directConnection") != ["true"]
                ):
                    raise ValueError
            elif kind in {"mysql", "sqlserver"}:
                value = json.loads(raw)
                if value.keys() - {"host", "user", "password", "port", "database"}:
                    raise ValueError
                self._allow_host(value.get("host"))
            elif kind == "azure_blob":
                values = dict(part.split("=", 1) for part in raw.rstrip(";").split(";"))
                if (
                    values.keys()
                    - {
                        "AccountName",
                        "AccountKey",
                        "SharedAccessSignature",
                        "DefaultEndpointsProtocol",
                        "EndpointSuffix",
                    }
                    or values.get("DefaultEndpointsProtocol", "https") != "https"
                    or values.get("EndpointSuffix", "core.windows.net") != "core.windows.net"
                    or not values.get("AccountName", "").isalnum()
                ):
                    raise ValueError
            elif kind == "google_drive":
                value = json.loads(raw)
                if (
                    value.get("token_uri") != "https://oauth2.googleapis.com/token"
                    or value.get("type") != "service_account"
                    or value.get("universe_domain", "googleapis.com") != "googleapis.com"
                ):
                    raise ValueError
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValidationError(
                "Use a supported connection string and provider endpoint"
            ) from exc

    def _mongo_settings(self) -> dict[str, str] | None:
        for source_id, _, secret in self._rows("@deployment"):
            if source_id == "mongo":
                return self._decrypt(secret)
        return None

    def mongo_override(self) -> str | None:
        return (self._mongo_settings() or {}).get("uri")

    def initialize_mongo(self) -> str | None:
        saved = self._mongo_settings()
        if saved is not None:
            return saved.get("uri")
        if not self.settings.mongodb_uri or not self.settings.has_persistent_source_config_key:
            return None
        self._store(
            "@deployment",
            "mongo",
            "{}",
            {"uri": self.settings.mongodb_uri},
            replace_existing=False,
        )
        return self.mongo_override()

    def set_mongo_override(self, uri: str | None) -> None:
        # Keep an explicit environment selection so startup does not import the URI again.
        self._store("@deployment", "mongo", "{}", {"uri": uri} if uri is not None else {})
