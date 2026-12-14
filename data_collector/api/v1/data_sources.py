"""Direct and configurable workspace sources."""

from typing import Any

from flask import Blueprint, jsonify, request
from flask.typing import ResponseReturnValue
from pydantic import BaseModel, ConfigDict, Field

from data_collector.api.middleware import get_container, get_current_actor, require_auth
from data_collector.domain.exceptions import BadRequestError
from data_collector.domain.source_indexes import IndexChange
from data_collector.operations.backup_policy import BackupPolicies, BackupPolicy

data_sources_bp = Blueprint("data_sources_v1", __name__)
_SOURCE = "/workspaces/<wid>/sources/<sid>"


class SourceSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    definition: dict[str, Any]
    credentials: dict[str, str] = Field(default_factory=dict, max_length=3)


class SourceRowsQuery(BaseModel):
    limit: int = Field(default=25, ge=1, le=50)
    cursor: str | None = Field(default=None, max_length=4096)


class SourceAppendRequest(BaseModel):
    rows: list[dict[str, Any]] = Field(min_length=1, max_length=100)


class SourceFileRequest(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    content_base64: str = Field(max_length=699052)


class MongoSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    uri: str | None = Field(max_length=4096)


def _body() -> dict:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise BadRequestError("JSON object body is required")
    return data


@data_sources_bp.get("/workspaces/<wid>/sources")
@require_auth(is_mutation=False)
def list_workspace_sources(wid: str) -> ResponseReturnValue:
    return jsonify({"items": get_container().data_sources.list_sources(get_current_actor(), wid)})


@data_sources_bp.put(_SOURCE)
@require_auth(is_mutation=True)
def save_source_settings(wid: str, sid: str) -> ResponseReturnValue:
    dto = SourceSettingsRequest.model_validate(_body())
    return jsonify(
        get_container().data_sources.save(
            get_current_actor(), wid, sid, dto.definition, dto.credentials
        )
    )


@data_sources_bp.delete(_SOURCE)
@require_auth(is_mutation=True)
def reset_source_settings(wid: str, sid: str) -> ResponseReturnValue:
    get_container().data_sources.reset(get_current_actor(), wid, sid)
    return "", 204


@data_sources_bp.get(_SOURCE + "/rows")
@require_auth(is_mutation=False)
def read_source_rows(wid: str, sid: str) -> ResponseReturnValue:
    dto = SourceRowsQuery.model_validate(request.args.to_dict())
    return jsonify(
        get_container().data_sources.rows(
            get_current_actor(), wid, sid, limit=dto.limit, cursor=dto.cursor
        )
    )


@data_sources_bp.post(_SOURCE + "/rows")
@require_auth(is_mutation=True)
def append_source_rows(wid: str, sid: str) -> ResponseReturnValue:
    dto = SourceAppendRequest.model_validate(_body())
    return jsonify(
        get_container().data_sources.append_rows(get_current_actor(), wid, sid, dto.rows)
    ), 201


@data_sources_bp.get(_SOURCE + "/file")
@require_auth(is_mutation=False)
def get_source_file(wid: str, sid: str) -> ResponseReturnValue:
    return jsonify(get_container().data_sources.get_file(get_current_actor(), wid, sid, 524288))


@data_sources_bp.post(_SOURCE + "/file")
@require_auth(is_mutation=True)
def put_source_file(wid: str, sid: str) -> ResponseReturnValue:
    dto = SourceFileRequest.model_validate(_body())
    return jsonify(
        get_container().data_sources.put_file(
            get_current_actor(), wid, sid, dto.content_base64, dto.name
        )
    ), 201


@data_sources_bp.get(_SOURCE + "/indexes")
@require_auth(is_mutation=False)
def list_source_indexes(wid: str, sid: str) -> ResponseReturnValue:
    return jsonify(get_container().data_sources.indexes(get_current_actor(), wid, sid))


@data_sources_bp.post(_SOURCE + "/indexes")
@require_auth(is_mutation=True)
def change_source_index(wid: str, sid: str) -> ResponseReturnValue:
    dto = IndexChange.model_validate(_body())
    return jsonify(get_container().data_sources.index_change(get_current_actor(), wid, sid, dto))


@data_sources_bp.get("/deployment/mongodb")
@require_auth(is_mutation=False)
def deployment_mongo_status() -> ResponseReturnValue:
    return jsonify(get_container().data_sources.mongo_status(get_current_actor()))


@data_sources_bp.put("/deployment/mongodb")
@require_auth(is_mutation=True)
def change_deployment_mongo() -> ResponseReturnValue:
    dto = MongoSettingsRequest.model_validate(_body())
    return jsonify(get_container().data_sources.stage_mongo(get_current_actor(), dto.uri))


class McpResponseSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_output_bytes: int | None = Field(strict=True)


@data_sources_bp.get("/deployment/mcp")
@require_auth(is_mutation=False)
def deployment_mcp_status() -> ResponseReturnValue:
    container = get_container()
    container.data_sources.require_superadmin(get_current_actor())
    return jsonify(container.mcp_response_settings.status())


@data_sources_bp.put("/deployment/mcp")
@require_auth(is_mutation=True)
def change_deployment_mcp() -> ResponseReturnValue:
    container = get_container()
    actor = get_current_actor()
    container.data_sources.require_superadmin(actor)
    dto = McpResponseSettingsRequest.model_validate(_body())
    result = container.mcp_response_settings.set(dto.max_output_bytes)
    container.audit_service.record(
        tenant=None,
        actor_id=actor.principal_id,
        action="deployment.mcp_configure",
        target="deployment:mcp",
        decision="allow",
        metadata={"max_output_bytes": dto.max_output_bytes},
    )
    return jsonify(result)


class McpOAuthWritesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = Field(strict=True)


@data_sources_bp.put("/deployment/mcp/oauth-writes")
@require_auth(is_mutation=True)
def change_deployment_oauth_writes() -> ResponseReturnValue:
    container = get_container()
    actor = get_current_actor()
    container.data_sources.require_superadmin(actor)
    dto = McpOAuthWritesRequest.model_validate(_body())
    result = container.mcp_response_settings.set_oauth_writes(dto.enabled)
    container.audit_service.record(
        tenant=None,
        actor_id=actor.principal_id,
        action="deployment.mcp_oauth_writes_configure",
        target="deployment:mcp",
        decision="allow",
        metadata={"enabled": dto.enabled},
    )
    return jsonify(result)


@data_sources_bp.get("/deployment/backup")
@require_auth(is_mutation=False)
def deployment_backup_status() -> ResponseReturnValue:
    container = get_container()
    container.data_sources.require_superadmin(get_current_actor())
    cfg = container.settings
    store = BackupPolicies(
        container.mongo.db,
        default_path=cfg.backup_local_path,
        default_days=cfg.backup_retention_days,
    )
    return jsonify(store.get().model_dump())


@data_sources_bp.put("/deployment/backup")
@require_auth(is_mutation=True)
def change_deployment_backup() -> ResponseReturnValue:
    container = get_container()
    actor = get_current_actor()
    container.data_sources.require_superadmin(actor)
    policy = BackupPolicy.model_validate(_body())
    BackupPolicies(container.mongo.db).save(policy)
    container.audit_service.record(
        tenant=None,
        actor_id=actor.principal_id,
        action="deployment.backup_configure",
        target="deployment:backup",
        decision="allow",
        metadata={"provider": policy.provider, "retention_days": policy.retention_days},
    )
    return jsonify(policy.model_dump())
