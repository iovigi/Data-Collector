"""Validated requests for indexes on configured database sources."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

IndexName = Annotated[str, Field(min_length=1, max_length=63, pattern=r"^[A-Za-z0-9_-]+$")]
IndexField = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$")
]

INDEX_METHODS = {
    "postgresql": ("btree", "hash", "gin", "gist", "brin"),
    "mysql": ("btree", "fulltext", "spatial"),
    "sqlserver": ("nonclustered", "columnstore"),
    "mongodb": ("btree", "hashed", "text", "2dsphere"),
}


class IndexKey(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: IndexField
    order: Literal["asc", "desc"] = "asc"


class IndexDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: IndexName
    method: Literal[
        "btree",
        "hash",
        "gin",
        "gist",
        "brin",
        "fulltext",
        "spatial",
        "nonclustered",
        "columnstore",
        "hashed",
        "text",
        "2dsphere",
    ]
    keys: Annotated[list[IndexKey], Field(min_length=1, max_length=16)]
    unique: bool = False

    @model_validator(mode="after")
    def validate_keys(self) -> IndexDefinition:
        if len({key.field for key in self.keys}) != len(self.keys):
            raise ValueError("An index cannot repeat a key field")
        if self.method in {"hash", "hashed", "spatial", "2dsphere"} and len(self.keys) != 1:
            raise ValueError("This index method requires exactly one key")
        if self.method not in {"btree", "nonclustered"} and (
            self.unique or any(key.order != "asc" for key in self.keys)
        ):
            raise ValueError("This index method does not accept unique or descending keys")
        return self


class IndexChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["create", "replace", "drop"]
    existing_name: IndexName | None = None
    definition: IndexDefinition | None = None
    apply: bool = False

    @model_validator(mode="after")
    def validate_operation(self) -> IndexChange:
        if (self.operation != "create") != (self.existing_name is not None):
            raise ValueError("Select an existing index for replacement or removal")
        if (self.operation != "drop") != (self.definition is not None):
            raise ValueError("Supply the index definition when creating or replacing")
        return self
