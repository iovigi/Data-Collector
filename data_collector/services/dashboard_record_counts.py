"""Durable workspace counts with a bounded background refresh."""

from __future__ import annotations

import logging
from datetime import UTC, timedelta
from threading import BoundedSemaphore, Thread
from typing import Any
from uuid import uuid4

from pymongo import timeout
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from data_collector.domain.entities import utc_now

logger = logging.getLogger(__name__)
_FRESH_FOR = timedelta(minutes=5)
_RETRY_AFTER = timedelta(seconds=30)
_COUNT_TIMEOUT = 30
_LEASE_KEY = "active-record-count-refresh"


class DashboardRecordCounts:
    def __init__(self, db: Database[Any]) -> None:
        self._source = db.records
        self._snapshots = db.dashboard_snapshots
        self._slot = BoundedSemaphore(1)

    def get(self, workspace_id: str, *, wait_for_first: bool = False) -> dict[str, Any]:
        key = f"active-records:{workspace_id}"
        with timeout(2):
            snapshot = self._snapshots.find_one({"_id": key}) or {}
        now = utc_now()
        as_of = snapshot.get("as_of")
        if as_of is not None and as_of.tzinfo is None:
            as_of = as_of.replace(tzinfo=UTC)
        if as_of is not None and now - as_of < _FRESH_FOR:
            return self._response(snapshot, "ready")
        retry_at = snapshot.get("retry_at")
        if retry_at is not None and retry_at.replace(tzinfo=UTC) > now:
            return self._response(snapshot, "stale" if as_of else "unavailable")

        if self._slot.acquire(blocking=False):
            thread = Thread(
                target=self._refresh,
                args=(workspace_id, key),
                daemon=True,
                name="dc-dashboard-count",
            )
            try:
                thread.start()
            except RuntimeError:
                self._slot.release()
                raise
            if wait_for_first and as_of is None:
                # The legacy combined endpoint can wait briefly for a small cold workspace.
                thread.join(timeout=2)
                with timeout(2):
                    latest = self._snapshots.find_one({"_id": key}) or {}
                if "records_active" in latest:
                    return self._response(latest, "ready")
        return self._response(snapshot, "stale" if as_of else "pending")

    @staticmethod
    def _response(snapshot: dict[str, Any], status: str) -> dict[str, Any]:
        as_of = snapshot.get("as_of")
        result = {
            "as_of": as_of.replace(tzinfo=UTC).isoformat() if as_of else None,
            "status": status,
        }
        if "records_active" in snapshot:
            result["records_active"] = snapshot["records_active"]
        return result

    def _refresh(self, workspace_id: str, key: str) -> None:
        owner = uuid4().hex
        lease = {"_id": _LEASE_KEY, "owner": owner}
        acquired = False
        try:
            now = utc_now()
            with timeout(2):
                try:
                    self._snapshots.update_one(
                        {"_id": _LEASE_KEY, "expires_at": {"$lte": now}},
                        {"$set": {"owner": owner, "expires_at": now + timedelta(seconds=60)}},
                        upsert=True,
                    )
                except DuplicateKeyError:
                    return  # Another process is already counting.
                acquired = True
                latest = self._snapshots.find_one({"_id": key}) or {}
                cutoff = now - _FRESH_FOR
                if latest.get("as_of") and latest["as_of"].replace(tzinfo=UTC) > cutoff:
                    return
                if latest.get("retry_at") and latest["retry_at"].replace(tzinfo=UTC) > now:
                    return
            try:
                with timeout(_COUNT_TIMEOUT):
                    count = self._source.count_documents(
                        {"workspace_id": workspace_id, "deleted_at": None},
                        maxTimeMS=_COUNT_TIMEOUT * 1000,
                    )
            except PyMongoError:
                with timeout(2):
                    self._snapshots.update_one(
                        {"_id": key},
                        {"$set": {"retry_at": utc_now() + _RETRY_AFTER}},
                        upsert=True,
                    )
                logger.warning("Workspace active record count refresh failed", exc_info=True)
                return
            snapshot = {"records_active": count, "as_of": utc_now()}
            with timeout(2):
                self._snapshots.update_one(
                    {"_id": key},
                    {"$set": snapshot, "$unset": {"retry_at": ""}},
                    upsert=True,
                )
        except PyMongoError:
            logger.warning("Workspace record count cache unavailable", exc_info=True)
        finally:
            try:
                if acquired:
                    with timeout(2):
                        self._snapshots.delete_one(lease)
            except PyMongoError:
                logger.warning("Workspace record count lease will expire", exc_info=True)
            finally:
                self._slot.release()
