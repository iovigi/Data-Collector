"""Administrative endpoints for physical MongoDB indexes on managed records."""

from __future__ import annotations

from typing import Any

from flask import Blueprint, jsonify, request
from flask.typing import ResponseReturnValue
from pydantic import BaseModel, ConfigDict, Field

from data_collector.api.middleware import get_container, get_current_actor, require_auth
from data_collector.api.schemas import SortSpec
from data_collector.services.record_index_service import IndexCreate, IndexDrop

record_indexes_bp = Blueprint(
    "record_indexes_v1", __name__, url_prefix="/collections/<cid>/indexes"
)


class IndexQueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filter: dict[str, Any] | None = None
    sort: list[SortSpec] | None = None
    fields: list[str] | None = None
    limit: int = Field(default=25, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=4096)
    execution_stats: bool = False
    compact: bool | None = None

    def query_args(self) -> dict[str, Any]:
        args = self.model_dump()
        args["filter_ast"] = args.pop("filter")
        return args


@record_indexes_bp.get("")
@require_auth()
def list_indexes(cid: str) -> ResponseReturnValue:
    return jsonify(get_container().record_indexes.list_indexes(get_current_actor(), cid))


@record_indexes_bp.get("/stats")
@require_auth()
def index_stats(cid: str) -> ResponseReturnValue:
    return jsonify(get_container().record_indexes.index_stats(get_current_actor(), cid))


@record_indexes_bp.post("/explain")
@require_auth()
def explain_query(cid: str) -> ResponseReturnValue:
    dto = IndexQueryRequest.model_validate(request.get_json())
    return jsonify(
        get_container().record_indexes.explain(get_current_actor(), cid, **dto.query_args())
    )


@record_indexes_bp.post("/recommend")
@require_auth()
def recommend_indexes(cid: str) -> ResponseReturnValue:
    dto = IndexQueryRequest.model_validate(request.get_json())
    return jsonify(
        get_container().record_indexes.recommend(get_current_actor(), cid, **dto.query_args())
    )


@record_indexes_bp.post("")
@require_auth(is_mutation=True)
def create_index(cid: str) -> ResponseReturnValue:
    dto = IndexCreate.model_validate(request.get_json())
    return jsonify(get_container().record_indexes.create(get_current_actor(), cid, dto))


@record_indexes_bp.post("/drop")
@require_auth(is_mutation=True)
def drop_index(cid: str) -> ResponseReturnValue:
    dto = IndexDrop.model_validate(request.get_json())
    return jsonify(get_container().record_indexes.drop(get_current_actor(), cid, dto))
