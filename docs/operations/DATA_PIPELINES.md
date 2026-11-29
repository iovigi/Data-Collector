# Data pipelines and SQL management

Open **Data pipelines** in a workspace. Managers can save a pipeline that reads a configured source or a stored MongoDB collection, maps input fields to destination columns, and runs successive batches. **Create pipeline** in Data Explorer fills in the stored collection ID. The existing collection source selector continues to control the Data Explorer view.

## Configure sources

Define sources in the workspace-scoped `COLLECTION_SOURCES` registry. See [Collection data sources](COLLECTION_DATA_SOURCES.md) for the common settings. Custom adapters can implement input reads. The standard image includes the PostgreSQL, MySQL and SQL Server connectors. The API and ETL worker use the same source registry, credentials and shared filesystem mounts.

| Source | Read configuration | Optional writes |
| --- | --- | --- |
| PostgreSQL | `kind: postgresql`, `dsn_env` with a PostgreSQL URI or libpq connection string, `db_schema`, `table`, `key` | `write_dsn_env` |
| MySQL | `kind: mysql`, `dsn_env` with a JSON connection object, `db_schema` set to the database name, `table`, `key` | `write_dsn_env` and an InnoDB table |
| SQL Server | `kind: sqlserver`, `dsn_env` with a JSON connection object including `database`, `db_schema`, `table`, `key` | `write_dsn_env` |
| External MongoDB | Existing `mongodb` source configuration | `write_uri_env`, a replica set and a database name different from the managed MongoDB database |
| Local CSV | Existing `local_file` source configuration | `writable: true`. Each batch creates a new file based on the configured filename and job ID |
| Azure Blob Storage and Google Drive | Existing file source configuration | Inputs |
| Stored MongoDB collection | Choose the collection in the pipeline | Input |

MySQL and SQL Server connection JSON has `host`, `user`, `password`, optional `port`, and optional `ssl_ca` pointing to a CA bundle. Use verified TLS in production. For MySQL, `db_schema` supplies the database for regular read and write connections. For SQL Server, put `database` in every regular connection JSON and use `master` for the admin connection. For PostgreSQL, prefer verified TLS in the DSN.

Set `key_type` to `integer`, `text` or `uuid` for SQL source reads. Use a unique, indexed, non-null key. Use separate database principals for reading, inserting and provisioning. The application resolves the named environment variables at runtime and sends only source metadata to the browser.

## Run a transfer

1. Select an input and a writable destination and map **destination column → input field**. A stored MongoDB collection exposes top-level JSON fields plus `@id` and `@created_at`. External MongoDB exposes its document fields. Map the destination SQL key or MongoDB `_id` explicitly.
2. Run a **Dry run** to check that the records can be read and mapped within the batch limits. It previews the extract and mapping. Database types and constraints are enforced when the destination accepts or rejects the actual insert.
3. Choose **Run first batch** and then **Run next batch**. See progress in the workspace Jobs screen. With `JOBS_ASYNC=true`, the normal `dc-worker` consumes the queue.

A batch has at most 1,000 rows and 8 MiB of mapped values. Missing mapped fields fail the batch. Nested values map to JSON strings for SQL, to document values for MongoDB, and to JSON cells in CSV. CSV preserves existing files and applies the existing spreadsheet formula escaping. Its output filename appears on the completed run. A SQL batch is one insert transaction. External MongoDB uses one majority-acknowledged transaction. A database constraint failure rolls back the batch.

Checkpoints are recorded after a successful write. The application claims a batch before touching its destination to protect against duplicate concurrent runs. If a connection fails during a write, inspect the destination and Jobs before recovery. The claim remains until the outcome is reconciled. A confirmed SQL rollback releases the claim for a manual retry. No automatic replay occurs after an uncertain result. A pipeline scans forward over its input, and completion means the scan reached the end. Scheduling, change capture and updates to previously transferred rows are outside this initial workflow.

## Manage SQL schema

Set `allow_schema_changes: true` on a source to show the **Database schema** panel. Preview each statement before applying it. The application generates only the following operations for the configured destination.

- **Create database** creates the exact `provision_database` using the separate `admin_dsn_env`. This requires database creation permission on the server.
- **Create table** creates the configured table using typed columns and a primary key on the configured pagination column. The normal write connection can be limited to a single database.
- **Add relationship** adds one foreign key to a table in the configured schema. Both columns must have compatible types. The database validates the existing rows.

To create several tables, configure a source entry for each table. An example relationship is `{"column":"customer_id","references_table":"customers","references_column":"id"}`. These operations preserve existing tables and rows. Transfer jobs add rows to explicitly writable destinations. Managed MongoDB remains outside the ETL destination registry.

## API

All endpoints are workspace-scoped. Configure credentials through deployment and use a workspace manager account for these operations.

- `GET /api/v1/workspaces/{wid}/data-sources`
- `GET|POST /api/v1/workspaces/{wid}/pipelines`
- `POST /api/v1/workspaces/{wid}/pipelines/{pid}/runs` accepts `{"dry_run":true}` or an applied run with `{"dry_run":false,"cursor":null}`. Pass the latest applied job's `output_ref.next_cursor` for the next batch.
- `POST /api/v1/workspaces/{wid}/data-sources/{sid}/schema` accepts an operation, column and relationship definitions, and `apply`. Preview is the default.
- `GET /api/v1/jobs/{jid}` returns ETL state and progress.
