"""Deployment-provisioned, read-only collection sources."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

WorkspaceId = Annotated[str, Field(pattern=r"^[a-f0-9]{24}$")]
SecretName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
Identifier = Annotated[str, Field(min_length=1, max_length=63, pattern=r"^[\w-]+$")]


class SourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    workspace_id: WorkspaceId
    name: str = Field(min_length=1, max_length=120)


class FileSource(SourceConfig):
    format: Literal["csv", "json", "jsonl", "ndjson"]


class LocalFileSource(FileSource):
    kind: Literal["local_file"]
    path: str = Field(min_length=1, max_length=2048)
    writable: bool = False


class AzureBlobSource(FileSource):
    kind: Literal["azure_blob"]
    connection_env: SecretName
    writable: bool = False
    container: str = Field(min_length=1, max_length=63)
    blob: str = Field(min_length=1, max_length=1024)


class GoogleDriveSource(FileSource):
    kind: Literal["google_drive"]
    credentials_env: SecretName
    folder_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,200}$")
    file_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,200}$")

    @model_validator(mode="after")
    def require_target(self) -> GoogleDriveSource:
        if not self.file_id and not self.folder_id:
            raise ValueError("Select a Google Drive file or folder")
        return self


class SQLSource(SourceConfig):
    kind: Literal["postgresql", "mysql", "sqlserver"]
    dsn_env: SecretName
    db_schema: Identifier
    table: Identifier
    key: Identifier
    key_type: Literal["integer", "text", "uuid"] = "integer"
    write_dsn_env: SecretName | None = None
    allow_schema_changes: bool = False
    admin_dsn_env: SecretName | None = None
    provision_database: Identifier | None = None


class PostgreSQLSource(SQLSource):
    kind: Literal["postgresql"]
    db_schema: Identifier = "public"


class MySQLSource(SQLSource):
    kind: Literal["mysql"]


class SQLServerSource(SQLSource):
    kind: Literal["sqlserver"]
    db_schema: Identifier = "dbo"


class MongoDBSource(SourceConfig):
    kind: Literal["mongodb"]
    uri_env: SecretName
    write_uri_env: SecretName | None = None
    database: str = Field(min_length=1, max_length=63)
    collection: str = Field(min_length=1, max_length=255)
    allow_schema_changes: bool = False
    id_type: Literal["object_id", "integer", "text"] = "object_id"


class CustomSource(SourceConfig):
    kind: Literal["custom"]


ConfiguredSource = Annotated[
    LocalFileSource
    | AzureBlobSource
    | GoogleDriveSource
    | PostgreSQLSource
    | MySQLSource
    | SQLServerSource
    | MongoDBSource
    | CustomSource,
    Field(discriminator="kind"),
]
SourceId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")]
