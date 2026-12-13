"""Pydantic v2 request/response DTOs for Data API v1."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from data_collector.domain.data_sources import SourceId


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class IssuePasswordResetRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    expires_in_minutes: int = Field(default=30, strict=True, ge=1, le=1440)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=10)


class CreateWorkspaceRequest(BaseModel):
    slug: str = Field(min_length=3, max_length=64)
    name: str = Field(min_length=1, max_length=120)


class AddMemberRequest(BaseModel):
    principal_id: str = Field(min_length=1)
    role: str = Field(pattern="^(admin|editor|viewer)$")


class CreateProjectRequest(BaseModel):
    slug: str = Field(min_length=3, max_length=64)
    name: str = Field(min_length=1, max_length=120)


class CreateCollectionRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    slug: str = Field(min_length=3, max_length=64)
    json_schema: dict[str, Any] = Field(default_factory=dict, alias="schema_json")
    searchable_fields: list[str] = Field(default_factory=list)
    sortable_fields: list[str] = Field(default_factory=lambda: ["created_at", "updated_at"])
    retention_days: int = Field(default=30, ge=1, le=3650)


class UpdateCollectionRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    json_schema: dict[str, Any] | None = Field(default=None, alias="schema_json")
    searchable_fields: list[str] | None = None
    sortable_fields: list[str] | None = None
    retention_days: int | None = Field(default=None, ge=1, le=3650)


class CreateRecordRequest(BaseModel):
    data: dict[str, Any]


class BatchCreateRecordsRequest(BaseModel):
    items: list[dict[str, Any]] = Field(min_length=1)


class RecordsExistRequest(BaseModel):
    """Which of these producer keys the collection already holds. Only the
    ingestion contract's key is indexed for this, so it is the only one."""

    key: Literal["dc_event.source_key"] = "dc_event.source_key"
    values: list[str] = Field(min_length=1, max_length=500)


class UpdateRecordRequest(BaseModel):
    patch: dict[str, Any]
    expected_version: int = Field(ge=1)


class SelectCollectionSourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: SourceId | None


class CollectionSourcePageRequest(BaseModel):
    source_id: SourceId
    limit: int = Field(default=25, ge=1, le=50)
    cursor: str | None = Field(default=None, max_length=4096)


class DeleteCollectionRequest(BaseModel):
    confirmation_token: str = Field(min_length=1, max_length=4096)
    confirm_slug: str = Field(min_length=1, max_length=64)


class DeleteRecordRequest(BaseModel):
    expected_version: int = Field(ge=1)


class SortSpec(BaseModel):
    field: str = Field(min_length=1, max_length=128)
    direction: str = Field(default="desc", pattern="^(asc|desc)$")


class SearchRecordsRequest(BaseModel):
    text: str | None = Field(default=None, min_length=1, max_length=200)
    filter: dict[str, Any] | None = None
    sort: list[SortSpec] | None = None
    fields: list[str] | None = None
    limit: int = Field(default=25, ge=1, le=100)
    cursor: str | None = None


class CreateApiKeyRequest(BaseModel):
    workspace_id: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=120)
    scopes: list[str] = Field(min_length=1)
    allowed_collection_ids: list[str] | None = None
    expires_in_days: int = Field(default=90, ge=1, le=365)


class AggregateRequest(BaseModel):
    group_by: list[str] | None = Field(default=None, max_length=3)
    metrics: list[dict[str, Any]] | None = Field(default=None, max_length=10)
    filter: dict[str, Any] | None = None
    having: list[dict[str, Any]] | None = Field(default=None, max_length=10)
    sort: list[dict[str, Any]] | None = Field(default=None, max_length=4)
    limit: int | None = Field(default=None, ge=1, le=500)


class DistinctValuesRequest(BaseModel):
    field: str = Field(min_length=1, max_length=128)
    filter: dict[str, Any] | None = None
    limit: int | None = Field(default=None, ge=1, le=200)


class HistogramRequest(BaseModel):
    date_field: str = Field(default="created_at", min_length=1, max_length=128)
    interval: str = Field(default="day", pattern="^(day|week|month)$")
    filter: dict[str, Any] | None = None


class BatchCollectionCountsRequest(BaseModel):
    collection_ids: list[str] = Field(min_length=1, max_length=100)
    include_trash: bool = False


class FulltextSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=512)
    fields: list[str] | None = Field(default=None, max_length=25)
    filter: dict[str, Any] | None = None
    limit: int | None = Field(default=None, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=2048)
    sort: str = Field(default="relevance", pattern="^(relevance|created_at_desc|created_at_asc)$")


class SearchPlanRequest(BaseModel):
    filter: dict[str, Any] | None = None
    sort: list[SortSpec] | None = Field(default=None, max_length=2)
    fields: list[str] | None = Field(default=None, max_length=50)
    mode: str = Field(default="structured", pattern="^(structured|fulltext)$")
    explain: bool = False
