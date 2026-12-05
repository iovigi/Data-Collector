"""Short-lived REST traffic measurements shared by API workers."""

from __future__ import annotations

from datetime import UTC, datetime
from time import monotonic, time
from typing import Any

from redis.exceptions import RedisError

_BUCKET_SECONDS = 10
_BUCKET_COUNT = 30
_ACTIVE_SECONDS = 60


class WorkspaceTraffic:
    def __init__(self, client: Any, namespace: str) -> None:
        self._redis = client
        self._prefix = f"dc:dashboard:traffic:v1:{namespace}"
        self._retry_after = 0.0

    def record(self, workspace_id: str, client_id: str, *, is_write: bool) -> None:
        if monotonic() < self._retry_after:
            return

        now = time()
        key = f"{self._prefix}:{workspace_id}"
        bucket = int(now) // _BUCKET_SECONDS
        direction = "write" if is_write else "read"
        requests_key = f"{key}:{bucket}:{direction}"
        clients_key = f"{key}:clients"
        try:
            with self._redis.pipeline(transaction=False) as pipe:
                pipe.incr(requests_key)
                pipe.expire(requests_key, (_BUCKET_COUNT + 2) * _BUCKET_SECONDS)
                pipe.zadd(clients_key, {client_id: now}, gt=True)
                pipe.zremrangebyscore(clients_key, "-inf", now - _ACTIVE_SECONDS)
                pipe.expire(clients_key, _ACTIVE_SECONDS * 2)
                pipe.execute()
        except (RedisError, ConnectionError, TimeoutError):
            self._retry_after = monotonic() + 10

    def snapshot(self, workspace_id: str) -> dict[str, Any] | None:
        now = time()
        current = int(now) // _BUCKET_SECONDS
        buckets = range(current - _BUCKET_COUNT, current)
        key = f"{self._prefix}:{workspace_id}"
        request_keys = [
            f"{key}:{bucket}:{kind}" for bucket in buckets for kind in ("read", "write")
        ]
        try:
            with self._redis.pipeline(transaction=False) as pipe:
                pipe.mget(request_keys)
                pipe.zcount(f"{key}:clients", f"({now - _ACTIVE_SECONDS}", "+inf")
                values, active_clients = pipe.execute()
        except (RedisError, ConnectionError, TimeoutError):
            return None

        return {
            "as_of": datetime.fromtimestamp(now, tz=UTC).isoformat(),
            "bucket_seconds": _BUCKET_SECONDS,
            "active_window_seconds": _ACTIVE_SECONDS,
            "active_clients": active_clients,
            "series": [
                {
                    "start": datetime.fromtimestamp(bucket * _BUCKET_SECONDS, tz=UTC).isoformat(),
                    "reads": int(reads or 0),
                    "writes": int(writes or 0),
                }
                for bucket, reads, writes in zip(buckets, values[::2], values[1::2], strict=True)
            ],
        }
