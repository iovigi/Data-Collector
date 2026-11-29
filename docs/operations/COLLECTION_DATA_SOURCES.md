# Collection data sources

Open a collection in Data Explorer and use **Change source** to set the view that opens for the collection. The picker shows sources configured for its workspace. Members with collection management permission can save the selection. Members with record read permission can browse the selected source and open **View stored MongoDB records**.

Existing collections and new collections open their stored MongoDB records until a manager changes the selection. The selection is saved in `collection_source_bindings`, keyed by collection ID. Switching sources leaves the collection's stored data, schema and indexes in place. Choose **Stored MongoDB records** in the picker to restore it as the default.

The source selector opens a read-only view. The collection's normal record, import, export, search and MCP endpoints operate on stored MongoDB records. Use [Data pipelines](DATA_PIPELINES.md) for writes to configured destinations and SQL schema management. The pipeline guide covers the MySQL and SQL Server connectors.

## Configure connectors

The standard container includes all connectors. For a Python installation, install the extras with `pip install ".[sources]"`. Add `COLLECTION_SOURCES` as a JSON object in the application environment. Replace the example workspace ID with the destination workspace's real ID. A source ID is unique within the deployment. Each entry authorizes its configured file, relation or collection for that workspace. Use dedicated read-only identities and datasets scoped to the intended workspace.

```json
{
  "local-feed": {
    "kind": "local_file",
    "workspace_id": "0123456789abcdef01234567",
    "name": "Local feed",
    "format": "jsonl",
    "path": "feeds/daily.jsonl"
  },
  "blob-reports": {
    "kind": "azure_blob",
    "workspace_id": "0123456789abcdef01234567",
    "name": "Azure reports",
    "format": "csv",
    "connection_env": "REPORTS_AZURE_CONNECTION",
    "container": "reports",
    "blob": "daily/events.csv"
  },
  "drive-report": {
    "kind": "google_drive",
    "workspace_id": "0123456789abcdef01234567",
    "name": "Drive report",
    "format": "json",
    "credentials_env": "REPORTS_GOOGLE_SERVICE_ACCOUNT",
    "file_id": "DRIVE_FILE_ID"
  },
  "postgres-events": {
    "kind": "postgresql",
    "workspace_id": "0123456789abcdef01234567",
    "name": "PostgreSQL events",
    "dsn_env": "REPORTS_POSTGRES_DSN",
    "db_schema": "public",
    "table": "events",
    "key": "id",
    "key_type": "integer"
  },
  "mongo-events": {
    "kind": "mongodb",
    "workspace_id": "0123456789abcdef01234567",
    "name": "External MongoDB events",
    "uri_env": "REPORTS_MONGODB_URI",
    "database": "reporting",
    "collection": "events",
    "id_type": "object_id"
  }
}
```

- For local files, set `COLLECTION_SOURCE_FILE_ROOT` to an absolute directory and mount it read-only in the API container. Source paths are relative to that directory.
- For Azure Blob Storage, supply a connection string with a read-scoped SAS in the named environment variable.
- For Google Drive, enable the Drive API, share the uploaded file with the service account and place the service-account JSON in the named environment variable. This adapter reads uploaded files via the Drive media API. Export a Google Sheet to CSV to use it as a file source.
- Files support UTF-8 CSV, JSON arrays of objects, JSONL and NDJSON. The file size limit defaults to 5 MiB and can be set with `COLLECTION_SOURCE_MAX_FILE_BYTES`. A file change invalidates earlier paging cursors.
- PostgreSQL uses a read-only transaction with a statement timeout. The configured key must be non-null, unique and indexed, with type `integer`, `text` or `uuid`.
- External MongoDB pages by `_id`. Use an indexed `_id` of one type across the source collection, configured as `object_id`, `integer` or `text`.
- Restart the API after changing the registry or process environment. Browser requests receive source names, kinds and IDs. Provider credentials are resolved server-side.

## Extend the adapter

Implement `SourceAdapter.read_page(position=..., limit=...)` in Python and return a `SourcePage` containing ordered row dictionaries and an optional JSON-safe continuation. Register a deployment source with `"kind": "custom"` and pass the trusted implementation to `create_app(settings, source_adapters={"configured-source-id": adapter})` in the application factory. Keep the adapter read-only and bound its execution time and returned data.

## API

- `GET /api/v1/collections/{cid}/source` returns the selection. The built-in source has a null ID.
- `GET /api/v1/collections/{cid}/sources` lists the workspace's configured sources for a collection manager.
- `PUT /api/v1/collections/{cid}/source` accepts `{"source_id":"local-feed"}`. Pass `{"source_id":null}` to restore the stored MongoDB view.
- `GET /api/v1/collections/{cid}/source/rows?source_id=local-feed&limit=25` returns rows for the current external source. Reuse `next_cursor` while the source remains selected. Pages are capped at 50 rows and approximately 1 MiB.
