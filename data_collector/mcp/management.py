"""Dispatch supported UI operations to the same REST handlers as the browser."""

from __future__ import annotations

from contextlib import closing
from threading import Lock
from typing import TYPE_CHECKING, Any

from flask import Flask
from werkzeug.test import EnvironBuilder

from data_collector.bff.allowlist import is_allowed_backend_path
from data_collector.domain.exceptions import AuthorizationError, DomainError, ValidationError
from data_collector.domain.identities import Actor

if TYPE_CHECKING:
    from data_collector.container import Container

# Credential issuance, account recovery and deployment administration retain their
# existing human-session boundary. File downloads use the dedicated MCP transports.
_HUMAN_ONLY = {"me/password", "keys", "workspaces"}


class Management:
    def __init__(self) -> None:
        self._app: Flask | None = None
        self._lock = Lock()

    def _rest_app(self, container: Container) -> Flask:
        from data_collector.api.errors import register_error_handlers
        from data_collector.api.middleware import register_middleware
        from data_collector.api.v1 import create_v1_blueprint

        with self._lock:
            if self._app is None:
                app = Flask(__name__)
                app.extensions["container"] = container
                register_middleware(app, container)
                register_error_handlers(app)
                app.register_blueprint(create_v1_blueprint())
                self._app = app
            return self._app

    def request(
        self,
        container: Container,
        actor: Actor,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        from data_collector.api.middleware import MCP_ACTOR_ENV

        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise ValidationError("Unsupported management method")
        if not is_allowed_backend_path(path):
            raise ValidationError("Use an allowlisted relative API path without /api/v1")
        if (
            path.startswith(("deployment/", "keys/"))
            or "/mcp/" in path
            or path.startswith("invitations/")
            and path.endswith("/accept")
            or method == "DELETE"
            and "/records/" in path
            or path.endswith("/password-reset")
            or path.endswith("/result")
            or path in _HUMAN_ONLY
            and method != "GET"
        ):
            raise AuthorizationError(
                "Use the appropriate browser or REST session for this operation"
            )
        if actor.allowed_collection_ids is not None:
            prefix = path.split("/")
            if (
                len(prefix) < 2
                or prefix[0] != "collections"
                or prefix[1] not in actor.allowed_collection_ids
            ):
                raise AuthorizationError("Use a workspace credential for management operations")
        app = self._rest_app(container)
        with closing(
            EnvironBuilder(
                path=f"/api/v1/{path}",
                method=method,
                json=body,
                query_string=query,
                environ_overrides={MCP_ACTOR_ENV: actor},
            )
        ) as builder:
            response = app.response_class.from_app(app, builder.get_environ(), buffered=True)
        with closing(response):
            result = response.get_json(silent=True)
            if response.status_code >= 400:
                error = result.get("error", {}) if isinstance(result, dict) else {}
                exc = DomainError(
                    error.get("message", "The REST operation failed"), details=error.get("details")
                )
                exc.mcp_code = error.get("code", "INVALID_ARGUMENT")
                raise exc
            return {"status": response.status_code, "result": result}
