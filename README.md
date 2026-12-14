# Data Collector 2.0

Data Collector is a multi-tenant platform for collecting, browsing, and moving data across managed MongoDB collections, external databases, and files. Organize data into workspaces, projects, and collections. Use the web console for day-to-day work, the REST API for integrations, and Model Context Protocol (MCP) for clients such as Claude and ChatGPT. The application uses Flask, a React and Vite web console, and Redis/RQ for background jobs.

- **Data Explorer** offers record editing, structured filters, and text search in managed collections without a full-text index. Sort by creation date, newest or oldest first. An optional full-text service supports indexed search.
- **Imports and exports** support background jobs. Keep the export tab open and signed in for automatic download when it finishes, or download the result later from **Jobs**.
- Connect PostgreSQL, MySQL, SQL Server, external MongoDB, local files, Azure Blob Storage, and Google Drive in **Data sources**. Read records, append rows, or create and download files where the provider and workspace role allow it.
- **Data pipelines** map fields and transfer records in batches, with dry runs and progress in **Jobs**. Authorized users can preview supported SQL schema changes before applying them.

## Quickstart with Docker Compose

Install Docker with the Compose plugin. From the repository root, copy the environment template.

```bash
cp .env.example .env
```

Set unique values in `.env` for `JWT_SECRET_KEY`, `INTENT_SECRET_KEY`, and `WEB_SESSION_SECRET`. Generate each value separately with `python -c "import secrets; print(secrets.token_hex(32))"`.

For local use, set the allowed browser origins as a JSON array and point the built-in OAuth issuer to the local MCP server.

```dotenv
ALLOWED_ORIGINS=["http://127.0.0.1:8000","http://localhost:3000"]
MCP_PUBLIC_URL=http://127.0.0.1:8001/mcp
AUTH_ISSUER=http://127.0.0.1:8001
```

```bash
docker compose up -d --build
docker compose exec api data-collector ensure-indexes
docker compose exec api data-collector admin bootstrap --email admin@example.com
```

The bootstrap command prompts for a password of at least 12 characters. Open the [web console](http://127.0.0.1:8000/), sign in, and create a workspace, project, and collection.

| Service | Local address |
| --- | --- |
| Web console | [http://127.0.0.1:8000/](http://127.0.0.1:8000/) |
| REST API schema (OpenAPI) | [http://127.0.0.1:8000/api/v1/openapi.json](http://127.0.0.1:8000/api/v1/openapi.json) |
| Readiness check | [http://127.0.0.1:8000/health/ready](http://127.0.0.1:8000/health/ready) |
| Streamable HTTP MCP | `http://127.0.0.1:8001/mcp` |

Compose supplies the internal MongoDB and Redis URLs. The `mongo_data` volume stores the managed collections. The `artifacts_data` volume stores imports, exports, and the SQLite connection settings. Preserve both volumes and the settings encryption key when upgrading.

## Data sources and the managed MongoDB connection

Open **Data sources** in a workspace to add and use external providers. Set `SOURCE_CONNECTION_HOSTS` for dynamic database connections and `COLLECTION_SOURCE_FILE_ROOT` for local files. Workspace admins and owners can manage connection settings through the web console or REST. MCP connection management requires a workspace access token with `sources:manage` and `MCP_ALLOW_WRITES=true`. Definitions in `COLLECTION_SOURCES` also work and can serve as defaults.

The API, MCP server, and worker share the SQLite file at `<STORAGE_DIR>/.data-sources.sqlite`. Use `SOURCE_CONFIG_DB` to specify a different persistent path and `SOURCE_CONFIG_KEY` to provide a dedicated encryption key. A configured `JWT_SECRET_KEY` supplies the default key material.

On the first start with no saved connection choice and a persistent encryption key, Data Collector imports the current `MONGODB_URI` from the environment into encrypted SQLite settings. Later starts use the saved URI. `MONGODB_DB` still determines which database holds the managed collections, so the import leaves existing records in place. Deployment administrators can stage a new URI for the same server and database under **Change managed connection**, or choose **Use environment** to return to `MONGODB_URI`. Restart the API, MCP server, and worker together to apply the choice.

## Index Management

Inspect MongoDB indexes and diagnose structured searches from a collection's **Index Management** page or through MCP. The [index management guide](docs/operations/RECORD_INDEX_MANAGEMENT.md) covers permissions, confirmation, and the Atelier contact lookup workflow.

## Local development

Use Python 3.12 or newer, Node.js 22 or newer, and Docker Compose for MongoDB and Redis. Set up `.env` as described above. Set `JOBS_ASYNC=true` in `.env` to test queued jobs.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev,sources]"
docker compose -f compose.yaml -f compose.dev.yaml up -d mongo redis
data-collector ensure-indexes
data-collector admin bootstrap --email admin@example.com
```

On Windows PowerShell, activate the environment with `.venv\Scripts\Activate.ps1`. For the web console, start the Flask app with its session routes from the repository root.

```bash
flask --app data_collector.hosting.iis_app:build_application run --host 127.0.0.1 --port 8000
```

In a second terminal, start Vite and open [http://localhost:3000](http://localhost:3000).

```bash
cd web
npm ci
npm run dev
```

Run `dc-worker` from the repository root for queued jobs and `dc-mcp-http` for the HTTP MCP server. For a local stdio client, run `dc-mcp-stdio` with a workspace API key in `DATA_COLLECTOR_API_KEY`.

## Verification

Run the backend checks from the repository root.

```bash
ruff check data_collector tests
mypy data_collector
pytest tests --cov=data_collector --cov-report=term-missing
bandit -r data_collector -ll
```

Run the frontend checks from `web/`.

```bash
npm run lint
npm run typecheck
npm run test
npm run build
```

[GitHub Actions](https://github.com/iovigi/Data-Collector/actions/workflows/ci.yml) also runs database integration checks and builds the application image.

## Documentation

- [Dynamic data sources, REST, and MCP operations](docs/operations/DYNAMIC_SOURCES.md)
- [Data pipelines and SQL schema management](docs/operations/DATA_PIPELINES.md)
- [Collection source adapters](docs/operations/COLLECTION_DATA_SOURCES.md)
- [Full-text search setup and operations](docs/search/OPERATIONS.md)
- [Connect Claude, ChatGPT, and other MCP clients](docs/mcp/setup.md)
- [Production deployment and backups](docs/operations/deployment.md) · [Operations runbook](docs/operations/runbook.md)
- [Architecture](docs/architecture/target-state.md) · [Architecture decision record](docs/adr/0001-incremental-flask-mongodb-refactor.md) · [Threat model](docs/architecture/threat-model.md) · [Security policy](SECURITY.md)
- [Original architecture audit](docs/architecture/current-state.md)
