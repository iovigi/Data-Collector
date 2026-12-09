"""Flask request-ID, authentication, rate limiting, and security headers middleware."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from functools import wraps
from typing import Any

from flask import Flask, Response, current_app, g, request

from data_collector.container import Container
from data_collector.domain.exceptions import (
    AuthenticationError,
    AuthorizationError,
    PayloadTooLargeError,
)
from data_collector.domain.identities import Actor
from data_collector.domain.policies import authorized_workspaces
from data_collector.infrastructure.logging import set_request_context
from data_collector.infrastructure.workspace_traffic import WorkspaceTraffic


def get_container() -> Container:
    return current_app.extensions["container"]  # type: ignore[no-any-return]


def get_current_actor() -> Actor:
    actor = getattr(g, "actor", None)
    if actor is None:
        raise AuthenticationError("Authentication required")
    return actor  # type: ignore[no-any-return]


def _measures_traffic() -> bool:
    rule = request.url_rule
    return bool(
        rule
        and rule.rule.startswith("/api/v1/")
        and "/dashboard/" not in rule.rule
        and request.method != "OPTIONS"
    )


def register_middleware(app: Flask, container: Container) -> None:
    traffic = WorkspaceTraffic(container.redis.client, container.mongo.db.name)
    app.extensions["workspace_traffic"] = traffic

    @app.before_request
    def _before_request() -> None:
        req_id = f"req_{uuid.uuid4().hex[:16]}"
        g.request_id = req_id
        set_request_context(req_id, req_id)

        if _measures_traffic():
            request.environ["dc.authorized_workspaces_token"] = authorized_workspaces.set(set())

        # Enforce body size limit (higher for batch endpoint)
        max_bytes = container.settings.max_json_body_bytes
        if request.path.endswith("/records/batch"):
            max_bytes = container.settings.max_batch_bytes
        elif request.path.endswith("/imports"):
            max_bytes = container.settings.max_import_bytes
        if request.content_length is not None and request.content_length > max_bytes:
            raise PayloadTooLargeError(f"Request body exceeds {max_bytes} bytes")

    @app.after_request
    def _after_request(resp: Response) -> Response:
        actor = getattr(g, "actor", None)
        if actor is not None and _measures_traffic() and resp.status_code < 400:
            workspaces = authorized_workspaces.get() or set()
            workspace_id = next(iter(workspaces)) if len(workspaces) == 1 else None
            if workspace_id:
                traffic.record(
                    workspace_id,
                    f"key:{actor.key_id}" if actor.key_id else f"user:{actor.principal_id}",
                    is_write=request.environ.get("dc.is_mutation", False),
                )

        req_id = getattr(g, "request_id", None)
        if req_id:
            resp.headers["X-Request-Id"] = req_id
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        # Everything is no-store unless a route explicitly opted in (hashed static assets).
        resp.headers["Cache-Control"] = getattr(g, "dc_cache_control", None) or "no-store"
        return resp

    @app.teardown_request
    def _reset_traffic_scope(_exc: BaseException | None) -> None:
        token = request.environ.pop("dc.authorized_workspaces_token", None)
        if token is not None:
            authorized_workspaces.reset(token)


MCP_ACTOR_ENV = "dc.internal.mcp_actor"


def require_auth(
    *, is_mutation: bool = False
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Authenticate caller via Bearer JWT or X-API-Key, then apply rate limit."""

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            container = get_container()
            auth_header = request.headers.get("Authorization", "")
            api_key_header = request.headers.get("X-API-Key", "")

            internal_actor = request.environ.get(MCP_ACTOR_ENV)
            if isinstance(internal_actor, Actor) and internal_actor.is_mcp:
                actor = internal_actor
            elif auth_header.startswith("Bearer "):
                token = auth_header[7:].strip()
                actor = container.auth_service.authenticate_bearer(token)
            elif api_key_header:
                actor = container.auth_service.authenticate_api_key(api_key_header.strip())
            else:
                raise AuthenticationError("Missing Bearer token or X-API-Key")

            if is_mutation and actor.is_mcp and not actor.mcp_allow_writes:
                raise AuthorizationError("MCP writes are disabled")
            g.actor = actor
            request.environ["dc.is_mutation"] = is_mutation
            limit = (
                container.settings.rate_limit_write_per_minute
                if is_mutation
                else container.settings.rate_limit_read_per_minute
            )
            container.redis.rate_limiter.check(
                f"actor:{actor.principal_id}:{'w' if is_mutation else 'r'}",
                limit,
                is_mutation=is_mutation,
            )
            return fn(*args, **kwargs)

        return wrapper

    return decorator
