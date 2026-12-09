"""CLI entrypoint for administration, migrations, and operational tasks."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import click

from data_collector.config import get_settings
from data_collector.container import build_container
from data_collector.domain.exceptions import DomainError


@click.group()
def main() -> None:
    """Data Collector 2.0 administration CLI."""
    from data_collector.hosting.env import load_deployment_env

    load_deployment_env()  # honours DC_ENV_FILE (IIS/Windows service deployments)


@main.group()
def admin() -> None:
    """Administrative commands."""


@admin.command("bootstrap")
@click.option("--email", required=True, help="Bootstrap admin email address")
@click.option(
    "--password",
    prompt=True,
    hide_input=True,
    confirmation_prompt=True,
    help="Admin password (>=12 chars)",
)
def bootstrap_admin(email: str, password: str) -> None:
    """Create initial superadmin account explicitly (never runs on app startup)."""
    cfg = get_settings()
    container = build_container(cfg, ensure_indexes=True)
    try:
        user = container.auth_service.bootstrap_admin(email, password)
        click.echo(json.dumps({"status": "created", "user": user}))
    except DomainError as exc:
        click.echo(json.dumps({"error": exc.code, "message": exc.message}), err=True)
        sys.exit(1)
    finally:
        container.close()


@main.command("ensure-indexes")
def ensure_indexes() -> None:
    """Create or verify MongoDB indexes."""
    cfg = get_settings()
    container = build_container(cfg, ensure_indexes=True)
    container.close()
    click.echo("Indexes verified.")


@main.command("ensure-dashboard-indexes")
def ensure_dashboard_indexes() -> None:
    """Create or verify the additive MongoDB dashboard indexes."""
    container = build_container(get_settings())
    try:
        container.mongo.ensure_dashboard_indexes()
    finally:
        container.close()
    click.echo("Dashboard indexes verified.")


@main.command("backup")
@click.option("--mongodump", default="mongodump", show_default=True)
@click.option("--fallback-directory", type=click.Path(path_type=Path), required=True)
@click.option("--mongo-uri", default=None)
@click.option("--database", default=None)
@click.option("--retention-days", type=click.IntRange(1, 3650), default=None)
def backup(
    mongodump: str,
    fallback_directory: Path,
    mongo_uri: str | None,
    database: str | None,
    retention_days: int | None,
) -> None:
    """Create and publish a backup using the configured deployment destination."""
    from data_collector.operations.backup import run_backup
    from data_collector.operations.backup_policy import BackupPolicies

    container = build_container(get_settings())
    try:
        cfg = container.settings
        policies = BackupPolicies(
            container.mongo.db,
            default_path=cfg.backup_local_path,
            default_days=retention_days
            if retention_days is not None
            else cfg.backup_retention_days,
        )
        env_file = os.environ.get("DC_ENV_FILE") or (".env" if Path(".env").is_file() else "")
        result = run_backup(
            cfg,
            policies.get(),
            policies.namespace(),
            fallback_path=fallback_directory,
            mongodump=mongodump,
            mongo_uri=mongo_uri or cfg.mongodb_uri,
            database=database or cfg.mongodb_db,
            env_file=Path(env_file) if env_file else None,
        )
    except DomainError as exc:
        raise click.ClickException(exc.message) from exc
    except Exception as exc:
        # Provider exceptions may contain credentials, request URLs, or account details.
        raise click.ClickException(f"Backup failed ({type(exc).__name__})") from None
    finally:
        container.close()
    click.echo(json.dumps({"archive": result[0], "expired_removed": result[1]}))


@main.command("decrypt-backup")
@click.argument("source", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.argument("destination", type=click.Path(dir_okay=False, path_type=Path))
def decrypt_backup(source: Path, destination: Path) -> None:
    """Verify and decrypt an encrypted backup into a ZIP."""
    from data_collector.operations.backup import decrypt_backup as decrypt

    try:
        decrypt(source, destination)
    except DomainError as exc:
        raise click.ClickException(exc.message) from exc
    except Exception as exc:
        raise click.ClickException(f"Backup decryption failed ({type(exc).__name__})") from None


@main.command("migrate-legacy")
@click.option("--workspace-id", required=True, help="Target workspace ID for legacy records")
@click.option("--project-id", required=True, help="Target project ID")
@click.option("--source-collection", required=True, help="Legacy MongoDB collection name")
@click.option("--target-collection-id", required=True, help="Target v2 collection ID")
@click.option("--dry-run/--apply", default=True, help="Preview migration without mutating")
def migrate_legacy(
    workspace_id: str,
    project_id: str,
    source_collection: str,
    target_collection_id: str,
    dry_run: bool,
) -> None:
    """Migrate records from a legacy flat MongoDB collection into tenant-scoped `records`."""
    cfg = get_settings()
    container = build_container(cfg)
    try:
        db = container.mongo.db
        count = db[source_collection].count_documents({})
        click.echo(json.dumps({"source": source_collection, "count": count, "dry_run": dry_run}))
        if dry_run or count == 0:
            return
        migrated = 0
        for doc in db[source_collection].find({}):
            legacy_id = str(doc.pop("_id"))
            container.records.insert_one(
                workspace_id=workspace_id,
                project_id=project_id,
                collection_id=target_collection_id,
                data=doc,
                created_by="migration",
                source={
                    "type": "migration",
                    "legacy_collection": source_collection,
                    "legacy_id": legacy_id,
                },
            )
            migrated += 1
        click.echo(json.dumps({"migrated": migrated}))
    finally:
        container.close()
