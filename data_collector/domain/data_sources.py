"""Deployment-provisioned, read-only collection sources."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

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


class AzureBlobSource(FileSource):
    kind: Literal["azure_blob"]
    connection_env: SecretName
    container: str = Field(min_length=1, max_length=63)
    blob: str = Field(min_length=1, max_length=1024)


class GoogleDriveSource(FileSource):
    kind: Literal["google_drive"]
    credentials_env: SecretName
    file_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,200}$")


class PostgreSQLSource(SourceConfig):
    kind: Literal["postgresql"]
    dsn_env: SecretName
    db_schema: Identifier = "public"
    table: Identifier
    key: Identifier
    key_type: Literal["integer", "text", "uuid"] = "integer"


class MongoDBSource(SourceConfig):
    kind: Literal["mongodb"]
    uri_env: SecretName
    database: str = Field(min_length=1, max_length=63)
    collection: str = Field(min_length=1, max_length=255)
    id_type: Literal["object_id", "integer", "text"] = "object_id"


class CustomSource(SourceConfig):
    kind: Literal["custom"]


ConfiguredSource = Annotated[
    LocalFileSource
    | AzureBlobSource
    | GoogleDriveSource
    | PostgreSQLSource
    | MongoDBSource
    | CustomSource,
    Field(discriminator="kind"),
]
SourceId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")]
