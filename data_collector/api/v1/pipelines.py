"""Workspace data pipelines and managed schema operations."""

from flask import Blueprint, jsonify, request
from flask.typing import ResponseReturnValue

from data_collector.api.middleware import get_container, get_current_actor, require_auth
from data_collector.domain.exceptions import BadRequestError
from data_collector.domain.pipelines import PipelineDefinition, PipelineRunRequest, SchemaOperation

pipelines_bp = Blueprint("pipelines_v1", __name__)


def _body() -> dict:
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise BadRequestError("JSON object body is required")
    return body


@pipelines_bp.get("/workspaces/<wid>/data-sources")
@require_auth(is_mutation=False)
def list_data_sources(wid: str) -> ResponseReturnValue:
    return jsonify({"items": get_container().pipelines.options(get_current_actor(), wid)}), 200


@pipelines_bp.get("/workspaces/<wid>/pipelines")
@require_auth(is_mutation=False)
def list_pipelines(wid: str) -> ResponseReturnValue:
    items = get_container().pipelines.list_pipelines(get_current_actor(), wid)
    return jsonify({"items": items}), 200


@pipelines_bp.post("/workspaces/<wid>/pipelines")
@require_auth(is_mutation=True)
def create_pipeline(wid: str) -> ResponseReturnValue:
    definition = PipelineDefinition.model_validate(_body())
    return jsonify(get_container().pipelines.create(get_current_actor(), wid, definition)), 201


@pipelines_bp.post("/workspaces/<wid>/pipelines/<pid>/runs")
@require_auth(is_mutation=True)
def submit_pipeline(wid: str, pid: str) -> ResponseReturnValue:
    dto = PipelineRunRequest.model_validate(_body())
    container = get_container()
    job = container.pipelines.submit(get_current_actor(), wid, pid, dto, container.job_queue)
    return jsonify(job), 202


@pipelines_bp.post("/workspaces/<wid>/data-sources/<sid>/schema")
@require_auth(is_mutation=True)
def manage_source_schema(wid: str, sid: str) -> ResponseReturnValue:
    dto = SchemaOperation.model_validate(_body())
    result = get_container().pipelines.schema(get_current_actor(), wid, sid, dto)
    return jsonify(result), 200
