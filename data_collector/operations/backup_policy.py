"""Deployment backup configuration shared by the UI and the scheduled runner."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pymongo import ReturnDocument
from pymongo.database import Database


class BackupPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    provider: Literal["local", "azure_blob", "google_drive"] = "local"
    retention_days: int = Field(default=14, strict=True, ge=1, le=3650)
    local_path: str = Field(default="", max_length=4096)
    azure_container: str = Field(default="", pattern=r"^(?:[a-z0-9][a-z0-9-]{1,61}[a-z0-9])?$")
    azure_prefix: str = Field(default="backups", pattern=r"^[a-zA-Z0-9/_-]{0,160}$")
    drive_folder_id: str = Field(default="", pattern=r"^[a-zA-Z0-9_-]{0,150}$")

    @model_validator(mode="after")
    def check_destination(self) -> BackupPolicy:
        if self.provider == "local" and self.local_path and not Path(self.local_path).is_absolute():
            raise ValueError("The local backup folder must be an absolute path")
        if self.provider == "azure_blob" and not self.azure_container:
            raise ValueError("An Azure Blob container is required")
        if self.provider == "google_drive" and not self.drive_folder_id:
            raise ValueError("A Google Drive folder ID is required")
        return self


class BackupPolicies:
    def __init__(
        self, db: Database[Any], *, default_path: str = "", default_days: int = 14
    ) -> None:
        self._settings = db.deployment_settings
        self._default = BackupPolicy(local_path=default_path, retention_days=default_days)

    def get(self) -> BackupPolicy:
        row = self._settings.find_one({"_id": "backup.policy.v1"})
        return BackupPolicy.model_validate(row["policy"]) if row else self._default

    def save(self, policy: BackupPolicy) -> BackupPolicy:
        self._settings.update_one(
            {"_id": "backup.policy.v1"},
            {"$set": {"policy": policy.model_dump()}},
            upsert=True,
        )
        return policy

    def namespace(self) -> str:
        row = self._settings.find_one_and_update(
            {"_id": "backup.namespace.v1"},
            {"$setOnInsert": {"namespace": uuid4().hex}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        assert row is not None
        return str(row["namespace"])
