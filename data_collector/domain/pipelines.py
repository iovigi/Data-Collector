"""Validated definitions for data transfers and create-only database operations."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from data_collector.domain.data_sources import Identifier, SourceId, WorkspaceId

_Limit = Annotated[int, Field(ge=1, le=1000)]
FieldName = Annotated[str, Field(min_length=1, max_length=200)]
ColumnType = Literal["integer", "decimal", "text", "boolean", "timestamp", "uuid"]


class PipelineDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    source_id: SourceId | None = None
    collection_id: WorkspaceId | None = None
    target_id: SourceId
    fields: dict[Identifier, FieldName] = Field(min_length=1, max_length=50)
    batch_size: _Limit = 100

    @model_validator(mode="after")
    def check_source(self) -> "PipelineDefinition":
        if (self.source_id is None) == (self.collection_id is None):
            raise ValueError("Select one input source or stored MongoDB collection")
        if self.source_id == self.target_id:
            raise ValueError("Choose a different destination")
        return self


class PipelineRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dry_run: bool = True
    cursor: str | None = Field(default=None, max_length=4096)


class ColumnDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Identifier
    type: ColumnType
    nullable: bool = True


class ForeignKey(BaseModel):
    model_config = ConfigDict(extra="forbid")

    column: Identifier
    references_table: Identifier
    references_column: Identifier


class SchemaOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["create_database", "create_table", "add_foreign_key"]
    columns: list[ColumnDefinition] = Field(default_factory=list, max_length=50)
    foreign_keys: list[ForeignKey] = Field(default_factory=list, max_length=20)
    apply: bool = False

    @model_validator(mode="after")
    def check_definition(self) -> "SchemaOperation":
        names = [column.name for column in self.columns]
        if self.operation == "create_table" and (
            not names
            or len(set(names)) != len(names)
            or any(key.column not in names for key in self.foreign_keys)
        ):
            raise ValueError("Specify distinct columns and valid foreign key columns")
        if self.operation == "add_foreign_key" and (bool(names) or len(self.foreign_keys) != 1):
            raise ValueError("Specify one relationship for the existing table")
        if self.operation == "create_database" and (names or self.foreign_keys):
            raise ValueError("Create the database and its tables separately")
        return self
