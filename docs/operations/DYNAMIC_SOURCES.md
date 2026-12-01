# Dynamic data sources

Open **Data sources** in a workspace. Workspace owners and admins with `sources:manage` can add or change a database or file provider. Readers can open configured sources. A user with `records:write` can append records or create files when the source enables the operation.

Settings are stored in a local SQLite database and credentials are encrypted. The default is `<STORAGE_DIR>/.data-sources.sqlite`. Use `SOURCE_CONFIG_DB` to choose a different persistent path. The API, MCP process and worker need to share this file and use the same `SOURCE_CONFIG_KEY`. The deployment JWT key supplies the default encryption material. Keep the configured key with the SQLite backup.

The existing `COLLECTION_SOURCES` environment registry continues to work. A local definition with the same workspace and source ID takes precedence. Resetting its settings restores the environment definition when one exists. Source configuration changes are available to the next request or job. Files and database rows persist independently of their connection settings.

## Connections

For dynamic database credentials, set `SOURCE_CONNECTION_HOSTS` to a JSON list of approved hostnames. PostgreSQL accepts a `postgresql://` URI. MongoDB accepts a single `mongodb://` endpoint with `directConnection=true`. MySQL and SQL Server accept a JSON object with `host`, `port`, `user`, `password`, and `database` as applicable. The deployment environment remains available for driver options beyond the dynamic forms. The cloud forms accept a public Azure Blob connection string or a Google service account JSON using the official Google token endpoint.

- SQL sources use separate read, write and database administration credentials. Writes append rows using the configured destination key.
- MongoDB sources can accept append operations through a distinct database with replica-set transactions. Managed MongoDB collections continue to use the existing collection endpoints.
- A dynamic local file path starts with the workspace UUID. Paths are relative to the existing `COLLECTION_SOURCE_FILE_ROOT`. The API can create workspace subdirectories when uploading.
- A local or Azure destination uses its configured path or blob name. Upload creates a new object. An existing object returns a conflict.
- A Drive source can use a file ID for reads and/or a shared folder ID for uploads. Upload returns the new file ID. Use a shared drive or a folder where the service account can create files.
- Direct files and record batches are capped at 512 KiB. Drive, Azure and local CSV/JSON rows can also be read through the existing paginated source adapters and used as pipeline inputs.

For existing saved settings, a blank credential field preserves its value. In REST or MCP, send an empty string for an optional credential slot to remove it. When first overriding an environment-defined source in the interface, provide its credentials explicitly.

## Managed MongoDB

A deployment administrator can open **Change managed connection**. On first startup with no saved connection choice, the app copies `MONGODB_URI` from the environment or `.env` into encrypted SQLite settings. Later startups use the saved URI. The database name still comes from `MONGODB_DB`. The interface stages a connection URI in SQLite after verifying the MongoDB server process identity and access to the same existing database. This operation is for changing access to the current database through another address or credentials. Database migration is a separate data transfer.

Restart all API, MCP and worker processes together after staging. Choose **Use environment** to use the current environment URI on subsequent restarts. The choice is saved and disables automatic import. In development without a configured `SOURCE_CONFIG_KEY` or `JWT_SECRET_KEY`, startup keeps using the environment URI because the generated key changes on restart. Workspace MCP tokens are scoped to their workspace. Deployment MongoDB settings require a deployment administrator session through the interface or REST.

## REST and MCP

| Action | REST workspace route under `/api/v1/workspaces/{wid}` | MCP tool |
| --- | --- | --- |
| List sources | `GET /sources` | `dc_list_sources` |
| Save settings | `PUT /sources/{sid}` | `dc_save_source` |
| Reset local settings | `DELETE /sources/{sid}` | `dc_reset_source` |
| Read records | `GET /sources/{sid}/rows?limit=25&cursor=…` | `dc_source_rows` |
| Append records | `POST /sources/{sid}/rows` | `dc_append_source_rows` |
| Read a file | `GET /sources/{sid}/file` | `dc_read_source_file` |
| Create a file | `POST /sources/{sid}/file` | `dc_create_source_file` |

Save connections with `{"definition":{…},"credentials":{…}}`. A definition contains `kind`, `name` and provider properties. SQL credential slots are `dsn_env`, `write_dsn_env`, and `admin_dsn_env`. MongoDB uses `uri_env` and `write_uri_env`. Azure uses `connection_env`, and Drive uses `credentials_env`. Supply the credential itself as the value of the slot. The server stores it separately and returns only metadata. For rows, submit `{"rows":[{…}]}`. For files, use `{"content_base64":"…","name":"…"}`. The `name` is used for Drive uploads.

MCP source configuration uses a workspace MCP access token with an explicit `sources:manage` grant and `MCP_ALLOW_WRITES=true`. When creating a token, enable **Manage data sources** for configuration access or **Allow changes** for row and file writes. Existing collection operations continue to address stored MongoDB records. Use the explicit source ID on the workspace routes and tools to address another source.

Deployment MongoDB status and staging use `GET|PUT /api/v1/deployment/mongodb`. Send `{"uri":"mongodb://…"}` to stage the override or `{"uri":null}` to restore the environment URI.

See [Data pipelines](DATA_PIPELINES.md) for batch transfers and SQL schema operations.

## Database indexes

Open **Data sources**, select **Indexes** on the configured table or collection, and choose **Create index**, **Replace**, or **Remove**. For changes, enable **Allow schema changes** on the source, configure write credentials with DDL permissions, and use an owner or admin account with `sources:manage`. Index inspection uses the read connection and `records:read`. The catalog marks system and constraint-backed indexes that the app protects. Changes apply to the selected source's physical table or collection. Managed MongoDB uses shared deployment indexes and is outside workspace index management.

| Database | Supported methods |
| --- | --- |
| PostgreSQL | B-tree, hash, GIN, GiST, BRIN |
| MySQL | B-tree, full-text, spatial |
| SQL Server | Nonclustered rowstore, nonclustered columnstore |
| External MongoDB | Ordered, hashed, text, 2dsphere |

Ordered indexes support compound keys, ascending or descending order, and uniqueness where the database supports it. The database checks column types, engine restrictions, and other dependencies. PostgreSQL and SQL Server replace indexes in one transaction. MySQL replacement uses one `ALTER TABLE` on InnoDB. MongoDB requires a different name for the replacement and builds it before removing the original. If the server does not allow the old and new definitions to coexist, replacement stops at the build step.

Use `GET /api/v1/workspaces/{wid}/sources/{sid}/indexes` to inspect indexes and available methods. Use `POST` on the same route for changes. For MCP, use `dc_list_source_indexes` and `dc_change_source_index`. Pass the same change payload as the `request` argument to the MCP tool. MCP changes require `sources:manage` on a workspace access token and `MCP_ALLOW_WRITES=true`.

```json
{
  "operation": "create",
  "definition": {
    "name": "idx_events_created_at",
    "method": "btree",
    "keys": [{"field": "created_at", "order": "desc"}],
    "unique": false
  },
  "apply": false
}
```

Set `apply` to `true` to execute. For `replace`, also send `existing_name`. For `drop`, send `existing_name` and omit `definition`.
