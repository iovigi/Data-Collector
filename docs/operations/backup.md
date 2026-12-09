# Deployment backups

A deployment superadmin can open **Workspace Settings → Deployment backups** and choose
Local folder, Azure Blob Storage, or Google Drive. Set retention to 1–3,650 days and
save the policy. The corresponding REST endpoints are `GET` and `PUT /api/v1/deployment/backup`
with a deployment superadmin session. The deployment-wide policy applies to the next run.

| Destination | Policy | Scheduled runner environment |
| --- | --- | --- |
| Local folder | Absolute path, or leave empty for the runner's fallback directory | Optional `BACKUP_ENCRYPTION_KEY` |
| Azure Blob Storage | Existing private container and optional blob prefix | `BACKUP_AZURE_CONNECTION_STRING` and `BACKUP_ENCRYPTION_KEY` |
| Google Drive | Folder ID in a Shared Drive | `BACKUP_GOOGLE_SERVICE_ACCOUNT_FILE` and `BACKUP_ENCRYPTION_KEY` |

Give the runner write and delete access to the selected destination. For Google Drive,
enable the Drive API and grant a dedicated service account the Manager role on a dedicated
Shared Drive so it can upload and remove expired backups. The folder ID is the last component
of the Drive folder URL. Install Data Collector with the `sources` extra for Azure and Google
support. IIS and Docker distributions already include it.

Generate a key once and store it separately from the destination and application host.
Keep old keys for as long as their backups.

```sh
python -c 'import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())'
```

Backups include the MongoDB database, local artifacts, a consistent snapshot of the
source registry, and the deployment environment file when present. Remote backups are
encrypted with AES-256-GCM before upload. For local backups use encryption or restrict
access to the directory. Provide protected temporary disk space for staging the dump,
ZIP, and encrypted copy. External databases and remote source files need their own
backup policies.

## Scheduling and retention

On IIS, point the scheduled task to the active release's
`C:\Sites\DataCollector\current\app\deploy\iis\Backup-DataCollector.ps1`. The script
uses the deployment environment and logs to `C:\ProgramData\DataCollector\logs\backup.log.txt`
by default. On Linux, run the CLI with the deployment environment and MongoDB Database Tools available.

```sh
data-collector backup --fallback-directory /var/backups/data-collector
```

Without a saved policy, the runner uses `BACKUP_LOCAL_PATH` (or its fallback folder)
and `BACKUP_RETENTION_DAYS` (14 days by default). After a successful publication,
retention removes expired bundles created by this deployment in the active destination.
Legacy backup files and backups left at a previous destination are retained. The next
backup uses the new destination after a provider change.

## Recovery rehearsal

Copy the chosen archive to a restricted restore location. For `.zip.enc`, supply the
original encryption key to the runner and verify the tag while decrypting.

```sh
data-collector decrypt-backup dc-backup-example.zip.enc recovery.zip
unzip recovery.zip -d recovery
mongorestore --uri="$MONGODB_URI" --gzip --archive=recovery/db.archive.gz \
  --nsFrom="${MONGODB_DB}.*" --nsTo='dc_rehearsal.*'
```

Check the records in the rehearsal database. Restore `artifacts/` to the configured
storage directory and `source-settings.sqlite` to the configured source registry path
when restoring a deployment. Handle `secrets/datacollector.env` as a credentials file.
