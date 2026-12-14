# MongoDB indexes for managed records

Open **Index Management** from a collection in the admin UI, or use the MCP tools below. The tools work on the MongoDB used by structured record search, including when a separate read-only MongoDB connection is configured for auxiliary full-text work. Indexes on external data sources have separate management tools.

## Physical layout and query behavior

All managed records are in the physical MongoDB collection `records`. A logical collection is identified by its `workspace_id`, `project_id` and `collection_id`. Structured searches also require `deleted_at: null`. A user field such as `business_key` is stored at `data.business_key`, and `company.region` maps to `data.company.region`. Record metadata such as `created_at` is at the document root, and public `id` maps to BSON `_id`.

`searchable_fields`, `sortable_fields` and the schema authorize logical field operations. The shared indexes that Data Collector creates at startup cover tenant scope and the default order, but they do not index every searchable field. Searches retain a signed keyset cursor and sort by `created_at DESC, _id DESC` by default. A date cursor also applies an inclusive timestamp bound so MongoDB can seek to the page timestamp. The original timestamp and ID predicate applies the tie-break. An explicit projection can omit the sort field, and search still retains the actual sort value internally when it creates the next cursor.

New indexes are non-unique B-tree partial indexes. Their partial filter fixes the three scope IDs and `deleted_at: null`. This lets keys start with the actual query field and excludes other logical collections and trashed rows from the index. Shared indexes and unmanaged indexes cannot be dropped through this feature. The catalog exposes the physical indexes applicable to the selected collection. Statistics for shared indexes are omitted because they cover multiple tenants. The physical namespace still has MongoDB's shared 64-index budget.

## Permissions and MongoDB privileges

| Action | Data Collector scope | Roles |
| --- | --- | --- |
| List, explain, report usage and size, recommend | `indexes:read` | Owner, admin |
| Preview or apply a create/drop operation | `indexes:manage` | Owner, admin |

Workspace membership and the credential's collection restrictions apply to every tool. Existing OAuth grants and MCP tokens keep their existing scopes. Request the new scopes explicitly in OAuth, or select **Inspect MongoDB indexes** and **Manage MongoDB indexes** when creating a personal MCP token. MCP mutations also require `MCP_ALLOW_WRITES=true`. REST bearer sessions and workspace API keys enforce the same collection policy.

The managed MongoDB account needs `find` and `listIndexes` for diagnostics, `collStats` and `indexStats` for metrics, and `createIndex` and `dropIndex` for DDL on `records`. Index statistics show observed operations and the reporting period for each responding node. Missing privileges or unsupported statistics produce unavailable metrics. Query plans omit record values, index bounds and topology names.

## Operations

| MCP tool | REST route under `/api/v1/collections/{id}/indexes` | Input |
| --- | --- | --- |
| `dc_list_indexes` | `GET` | Collection ID |
| `dc_index_stats` | `GET /stats` | Collection ID |
| `dc_explain_query` | `POST /explain` | Filter, sort, fields, limit and cursor from structured search |
| `dc_recommend_indexes` | `POST /recommend` | Same search options |
| `dc_create_index` | `POST` | Ordered keys with `asc` or `desc`, optional name prefix |
| `dc_drop_index` | `POST /drop` | Full physical name of an index created by this feature |

MCP takes `collection_id` as an argument. For explain and recommendations, start with the default `execution_stats: false`. Use `execution_stats: true` to execute one bounded search page with disk spills disabled and collect `executionTimeMillis`, `totalDocsExamined`, `totalKeysExamined` and `nReturned`. `nReturned` can include one extra row that Data Collector uses to detect the next page. The response shows winning stages, `COLLSCAN`, `IXSCAN` and blocking sort. It may show an `IXSCAN` on a shared sort index and still report many documents examined. When execution times out, the service tries to return a planner-only result. A timed-out execution has no measured counters. In a sharded pipeline with per-shard execution counters, document and key counts are summed and time is the maximum reported by a shard.

Use the same arguments as Atelier, including its cursor and projection. MCP explain defaults to the MCP search variant, which compacts records with an aggregation when `fields` is empty. The admin UI defaults to the REST variant. Set `compact: true` there to examine MCP compaction.

Both change tools default to `dry_run: true`. Review the generated name and definition, then call again with the same arguments, `dry_run: false` and the returned `confirmation_token`. For drop, also set `confirm_name` to the complete physical index name. Tokens are bound to the caller, credential, collection and operation and expire after five minutes. Confirmations are single-use. The audit trail records previews, accepted requests and outcomes.

Use the existing IIS deployment. Index Management only builds indexes after an explicit request. A create builds one index and index changes are serialized per managed database through Redis/Garnet. Explain calls are also serialized and time-bounded. Production builds can scan a populated physical collection and consume database CPU and temporary disk even when the resulting index is partial. Schedule an approved build during a quiet period. `INDEX_EXPLAIN_MAX_TIME_MS` defaults to 1500 ms and is capped by the structured search budget. `INDEX_BUILD_MAX_TIME_MS` defaults to 90000 ms and supports up to 240000 ms. Builds are synchronous, so the client and any proxy must allow the configured duration. After a disconnect or timeout, check the catalog before issuing a new confirmation.

## Atelier and `leads-contact-v2`

Use an EQ value and a representative IN batch. Keep the actual sort, projection and page size. First run the exact query with `dc_explain_query` against the deployment. Then compare a later page using its opaque cursor. Use `dc_recommend_indexes` to see whether a compatible index is already visible. For the default newest-first sort and an existing plan that examines many more records than it returns, preview this candidate with `dc_create_index`:

```json
{
  "collection_id": "<leads-contact-v2 ID>",
  "name": "leads_contact_business_key",
  "keys": [
    {"field": "business_key", "direction": "asc"},
    {"field": "created_at", "direction": "desc"},
    {"field": "id", "direction": "desc"}
  ],
  "dry_run": true
}
```

The physical keys are `data.business_key: 1, created_at: -1, _id: -1`. Production measurements should show that examined records are close to rows returned for selective keys, with no blocking sort for the actual IN batch. Compare the chosen index and examined keys on the first and later pages. Query shape, match density and IN list size can change MongoDB's plan. The API accepts up to 50 IN values per predicate.

The integration suite reproduces this workflow on MongoDB with 40,002 synthetic documents. Run it against a disposable MongoDB 7.0 server using `DC_TEST_MONGODB_URI` and `pytest tests/integration/test_record_indexes.py -s`. This test creates and drops its own isolated database and prints before/after counters.

- [MongoDB query plans and execution statistics](https://www.mongodb.com/docs/manual/tutorial/measure-index-use/)
- [MongoDB partial indexes](https://www.mongodb.com/docs/manual/core/index-partial/)
- [MongoDB index builds on populated collections](https://www.mongodb.com/docs/manual/core/index-creation/)
