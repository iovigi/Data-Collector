"""Deployment-level MCP response policy shared by all API and MCP processes."""

from __future__ import annotations

from threading import Lock
from time import monotonic
from typing import Any

from pymongo import timeout
from pymongo.database import Database
from pymongo.errors import PyMongoError

from data_collector.config import Settings
from data_collector.domain.exceptions import ValidationError

_SETTINGS_ID = "mcp.response.v1"


class McpResponseSettings:
    def __init__(self, db: Database[Any], settings: Settings) -> None:
        self._collection = db.deployment_settings
        self._settings = settings
        self._override: int | None = None
        self._next_refresh = 0.0
        self._lock = Lock()

    def status(self) -> dict[str, Any]:
        with self._lock:
            if monotonic() >= self._next_refresh:
                try:
                    with timeout(0.5):
                        doc = self._collection.find_one({"_id": _SETTINGS_ID})
                    self._override = doc["max_output_bytes"] if doc else None
                except PyMongoError:
                    # Keep the last known policy during MongoDB outages.
                    pass
                self._next_refresh = monotonic() + 5
            override = self._override
        env = self._settings.mcp_max_output_bytes
        maximum = env if override is None else override
        return {
            "override": override,
            "environment_default": env,
            "max_output_bytes": maximum,
            "safety_bytes": self._settings.mcp_json_safety_bytes,
        }

    def limit(self) -> int:
        status = self.status()
        return int(
            min(status["safety_bytes"], status["max_output_bytes"] or status["safety_bytes"])
        )

    def set(self, maximum: int | None) -> dict[str, Any]:
        if (
            maximum is not None
            and maximum != 0
            and not (4096 <= maximum <= self._settings.mcp_json_safety_bytes)
        ):
            raise ValidationError(
                "Set the MCP output budget to zero or between 4096 and safety_bytes"
            )
        with self._lock:
            self._collection.update_one(
                {"_id": _SETTINGS_ID}, {"$set": {"max_output_bytes": maximum}}, upsert=True
            )
            self._override = maximum
            self._next_refresh = monotonic() + 5
        return self.status()
