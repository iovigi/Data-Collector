# Admin Dashboard API Contracts

All existing `/api/v1/*` endpoints are preserved. The following extensions were added in Stage S1:

## Capabilities & Membership
- `GET /api/v1/workspaces/{wid}/capabilities` — server-computed role, effective scopes, and UI feature flags.
- `GET /api/v1/workspaces/{wid}/members` — paginated workspace members with resolved email and role.
- `PATCH /api/v1/workspaces/{wid}/members/{principalId}` — update member role (last-owner protected).
- `DELETE /api/v1/workspaces/{wid}/members/{principalId}` — remove member (last-owner protected).
- `POST /api/v1/workspaces/{wid}/transfer-ownership` — transfer workspace ownership.
- `POST /api/v1/workspaces/{wid}/invitations` — create 7-day single-use hashed invitation link.
- `GET /api/v1/workspaces/{wid}/invitations` — list workspace invitations.
- `POST /api/v1/invitations/{invitationId}/accept` — accept invitation with token.
- In **Members & Access**, copy the one-time invitation link or code when you create the invitation.
  The recipient opens `/invitations/accept` and enters the invited email address. A new user
  chooses a password. An existing user enters their current password. The browser endpoint
  `POST /api/auth/invitation` verifies the invitation and opens a session for the recipient.
- Accepting an invitation closes other pending invitations for the same email in that workspace.
  The user keeps the role granted by the accepted invitation or their existing membership.
  `POST /api/v1/invitations/{invitationId}/revoke` revokes a pending invitation.
- A deployment administrator who manages the workspace can generate a password reset for an
  active member via `POST /api/v1/workspaces/{wid}/members/password-reset` with `email` and an
  optional integer `expires_in_minutes` from 1 to 1,440. The default is 30 minutes and only the
  latest link can be used.
  The reset page reads lookup parameters from the query string and the secret proof from the URL
  fragment. `POST /api/auth/reset-password` consumes the link. Previous refresh tokens can no
  longer renew sessions, and existing access tokens expire on their normal schedule.
- Signed-in users can change their password from **Change password**. The personal endpoint
  `POST /api/v1/me/password` verifies `current_password` before applying `new_password`.
  It invalidates outstanding reset links and previous refresh tokens.
- `POST /api/v1/invitations/{invitationId}/revoke` — revoke pending invitation.

## Lifecycle, Jobs, Audit, Trash & M11 Management
- `PATCH /api/v1/workspaces/{wid}`, `POST /api/v1/workspaces/{wid}/archive`, `POST /api/v1/workspaces/{wid}/restore`
- `GET /api/v1/projects/{pid}`, `PATCH /api/v1/projects/{pid}`, `POST /api/v1/projects/{pid}/archive`, `POST /api/v1/projects/{pid}/restore`
- `GET /api/v1/workspaces/{wid}/jobs?status=&type=&limit=&cursor=`
- `GET /api/v1/workspaces/{wid}/audit?actor_id=&action=&decision=&limit=&cursor=`
- `GET /api/v1/collections/{cid}/records/trash?limit=&cursor=`
- `GET/PATCH/DELETE /api/v1/saved-queries/{sqid}`
- `GET/PATCH/DELETE /api/v1/workspaces/{wid}/webhooks/{hookId}`, `POST .../rotate-secret`, `GET .../deliveries`
- `GET /api/v1/workspaces/{wid}/dashboard/summary` returns the combined legacy response.
- `GET /api/v1/workspaces/{wid}/dashboard/activity` returns workspace counts, recent projects and jobs, and a 30-day breakdown of job states. `jobs_stuck` counts running jobs past the 30-minute worker timeout and requires job read access. Its Redis snapshot refreshes on demand after 60 seconds.
- `GET /api/v1/workspaces/{wid}/dashboard/records` returns the separate active managed-record count. Its MongoDB snapshot survives Redis eviction and application restarts. A stale or missing snapshot triggers a bounded background count, with a five-minute freshness window. The IIS release script adds the dashboard indexes automatically.
- Activity and record snapshots include `as_of` and `status` (`ready`, `stale`, `pending`, or `unavailable`). A cold request without a snapshot may return only the status and a null timestamp.
- `GET /api/v1/workspaces/{wid}/dashboard/traffic` returns 30 completed ten-second buckets of successful REST requests authorized in the workspace. It also returns the number of distinct users and API keys that made such a request in the past 60 seconds. Dashboard polling is excluded. These counters describe REST activity and have no historical backfill.
  - `job_activity` contains daily job creation counts for the last 30 UTC days, including today. Entries are ordered from oldest to newest and count each job under its current status. The field is `null` without `jobs:read`.

## Collection deletion (two-step, hard delete)
- `POST /api/v1/collections/{cid}/prepare-delete` — preflight, no data changes (counted as a **read** by the rate limiter). Returns
  `slug`, `status`, `records {active, trashed, total}`, `saved_queries {count, items[≤50]}`,
  `active_jobs {count, items[≤50]}` (queued/running jobs whose `params.collection_id` is this collection),
  `api_keys_restricted_to_collection`, a `confirmation_token` valid for 300 s and single-use, and a `correlation_id`.
- `DELETE /api/v1/collections/{cid}` with body `{"confirmation_token": "...", "confirm_slug": "<slug typed back>"}` —
  one request = **one write** against the per-principal write limit, regardless of record count. Returns
  `{collection_id, slug, deleted, correlation_id, records_deleted, saved_queries_deleted, jobs_cancelled, api_keys_detached, idempotency_keys_deleted}`.
- Errors: `404` collection not found or caller not a member · `403` missing `collection:delete`, collection-scoped API key,
  MCP actor, invalid/expired/foreign/already-used token · `422` typed slug does not match (token is **not** consumed; retype and retry).
- Authorization: new scope `collection:delete`. Granted to **owner** (all scopes) and **admin** roles; not to editor or viewer.
  An API key needs the scope explicitly in its `scopes` list *and* must not carry an `allowed_collection_ids` allowlist.
  Read-only MCP strips it, and the service refuses every MCP actor regardless of `MCP_ALLOW_WRITES` (no MCP tool exists for it).
- What is removed, in this order: collection flagged `status="deleting"` (hidden from listings, reads and writes return 404) →
  queued/running jobs set to `cancelled` → all records, active and trashed, in one `deleteMany({workspace_id, collection_id})` →
  saved queries → collection id `$pull`ed from API-key allowlists (a key left with `[]` keeps access to nothing; never widened to "all") →
  idempotency keys → the collection document → a final `deleteMany` sweep for records that raced in.
  Webhooks are workspace-scoped and schema migrations are not persisted, so neither holds a per-collection reference.
  If the process dies midway the collection stays hidden in `deleting`; run prepare + delete again to finish.
- Audit: `collection.delete_prepare` and `collection.delete` events with actor, slug, record count and `correlation_id`
  (shared by prepare and delete). Refusals are audited with `decision="deny"` and a `reason`; failures mid-delete with `decision="error"`.
- Capabilities: `features.can_delete_collections` is true only for owner/admin sessions that are not collection-scoped keys or MCP.

## Analytics (same engine as the MCP aggregation tools)
- `POST /api/v1/collections/{cid}/analytics/aggregate` — `{group_by[≤3], metrics[≤10] {op, field?, as?}, filter, having[], sort[], limit≤500}` → `{rows, truncated, coverage {matched, unknown{field:n}, freshness}}`.
  Ops: `count` (field optional: present-count), `fill_rate`, `count_distinct`, `sum`, `avg`, `min`, `max`, `p50` (MongoDB 7+).
- `POST .../analytics/distinct` — `{field, filter, limit≤200}` → top values with counts + coverage.
- `POST .../analytics/histogram` — `{date_field=created_at, interval day|week|month, filter}` → buckets (UTC; ISO weeks).
- `GET .../analytics/fields` — sampled field paths with types, fill rate, `groupable`.
- `records:read`; read rate limit; `422 QUERY_TOO_BROAD` when the time/memory budget is exceeded.

## MCP connections (admin)
- `GET /api/v1/workspaces/{wid}/mcp/connection-info` — MCP URL, OAuth metadata URLs, workspace, tools, writes flag.
- `POST /api/v1/workspaces/{wid}/mcp/connection-check` — outside-in probe of the public URLs (write-rate-limited).
- `GET|POST /api/v1/workspaces/{wid}/mcp/tokens`, `POST .../mcp/tokens/{id}/revoke` — personal MCP access tokens (`dcp_…`, shown once; signed-in users only; own tokens, or all for workspace managers).
- `GET /api/v1/workspaces/{wid}/mcp/grants`, `POST .../mcp/grants/{id}/revoke` — OAuth-connected clients bound to the workspace.
- `features.can_manage_all_mcp_connections` in capabilities.
