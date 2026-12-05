"""Bounded Redis snapshots for workspace dashboard reads."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from pymongo import timeout
from pymongo.errors import PyMongoError
from redis.exceptions import RedisError

from data_collector.domain.entities import utc_now
from data_collector.infrastructure.auxiliary_cache import AuxiliaryCache

logger = logging.getLogger(__name__)


class DashboardCache:
    def __init__(self, cache: AuxiliaryCache, namespace: str) -> None:
        self._cache = cache
        self._prefix = f"dc:dashboard:snapshot:v1:{namespace}"

    def get(
        self,
        *,
        workspace_id: str,
        section: str,
        max_age: int,
        load: Callable[[], dict[str, Any]],
        shared_refresh: bool = False,
    ) -> dict[str, Any]:
        key = f"{self._prefix}:{workspace_id}:{section}"
        retry_key = f"{key}:retry"
        snapshot, retry = self._cache.get_many_json([key, retry_key])
        if snapshot and snapshot["fresh_until"] > utc_now().timestamp():
            return {**snapshot["data"], "as_of": snapshot["as_of"], "status": "ready"}

        stale = (
            {**snapshot["data"], "as_of": snapshot["as_of"], "status": "stale"}
            if snapshot else None
        )
        if retry:
            return stale or {"as_of": None, "status": "unavailable"}

        lock_key = f"{self._prefix}:records:lock" if shared_refresh else f"{key}:lock"
        try:
            token = self._cache.acquire_lock(lock_key, ttl_seconds=15, raise_on_error=True)
        except (RedisError, ConnectionError, TimeoutError):
            return stale or {"as_of": None, "status": "unavailable"}
        if token is None:
            return stale or {"as_of": None, "status": "pending"}

        try:
            # A different worker may have finished between the first read and lock acquisition.
            latest, retry = self._cache.get_many_json([key, retry_key])
            if latest and latest["fresh_until"] > utc_now().timestamp():
                return {**latest["data"], "as_of": latest["as_of"], "status": "ready"}
            if retry:
                return stale or {"as_of": None, "status": "unavailable"}
            try:
                with timeout(3):
                    data = load()
            except PyMongoError:
                logger.warning("Dashboard snapshot %s unavailable", section)
                self._cache.set_json(retry_key, {"failed": True}, ttl_seconds=max_age)
                return stale or {"as_of": None, "status": "unavailable"}
            now = utc_now()
            as_of = now.isoformat()
            self._cache.set_json(
                key, {"data": data, "as_of": as_of, "fresh_until": now.timestamp() + max_age},
                ttl_seconds=86_400,
            )
            return {**data, "as_of": as_of, "status": "ready"}
        finally:
            self._cache.release_lock(lock_key, token)
