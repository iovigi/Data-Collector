# Reading large records and original files over MCP

Use the record ID from `dc_search_records` and keep the collection ID with it. For read-only
credentials, request `workspace:read` and `collection:read` for discovery, and
`records:read` to read individual records, fields and files. Collection-wide export jobs
require `export:read`. The workspace role and collection allowlist still apply.

## Find fields and download a file

1. Call `dc_get_record_metadata(collection_id, record_id)` to get the record version,
   timestamps and readable top-level field names. The database projection returns field
   names without sending their values to the application.
2. Use `dc_get_record_fields` with `fields: ["business", "audit.overview", "items.0.name"]`
   for the values you need. Dotted paths select nested values. Dynamic fields can be read
   even when they are absent from the schema. JSON Schema `writeOnly` and `x-sensitive`
   properties are excluded from these reads.
3. Call `dc_list_record_attachments` to identify top-level legacy Base64 fields, data
   URIs, BSON binary values and file references. Supply `fields` for nested attachments
   or legacy Base64 fields with arbitrary names. The list returns metadata and hashes.
4. Call `dc_download_attachment` with the field path. The result includes `filename`,
   `mime_type`, `size` in bytes, `sha256`, `encoding`, `record_version`, an optional
   `download_url` and its lifetime in seconds. Where the source has filename or MIME
   metadata, Data Collector uses it. Otherwise it derives a name and uses
   `application/octet-stream` when the type is unknown.
5. Open the link in a browser or download with an HTTP client. Keep the link private until it
   expires. If the download is interrupted, request a single HTTP byte range with
   `Range: bytes=<offset>-`. Responses include `Content-Length`, `ETag` and
   `Repr-Digest`. Calculate SHA-256 after completing the file and compare it with
   the value from the tool.

For the Kremena Studio acceptance case, resolve `dev-art-solutions` → `default-project` →
`marketing-audit` using the discovery tools. Use
`record_id: "6b1420b7e07f1ff8d9a98b42"` and `field: "pdf_base64"`. The tool decodes and
streams the stored bytes. A newly generated PDF has no role in this workflow.

## Read in chunks

Use `dc_read_attachment_chunk` to get decoded file bytes as independently Base64-encoded
chunks. Use `dc_read_field_chunk` for the UTF-8 bytes of a stored string, including a
legacy Base64 string, or for compact UTF-8 JSON of a readable object or array. Both tools
accept `offset`, `chunk_size` (maximum 65,536 bytes), and `record_version`. Start at
offset 0. Decode each `content_base64` independently and concatenate the bytes in order.
Pass the version from the first result and repeat at `next_offset` until it is null.
Validate accumulated size and SHA-256. A changed record returns an explicit conflict.
Clients with small response windows can request 1,024-byte chunks.

JSON-RPC responses that exceed the active budget return an error. When discovery results
skip large or attachment fields, `omitted_fields` identifies where to request the values
directly. `dc_describe_collection` reports the distinct field policies. If configured in
a collection's JSON Schema, `x-filterable-fields` sets the filter allowlist. Existing
collections retain the legacy filter defaults. Readable fields do not need to be listed
in the schema or the collection's searchable fields.

## Client workflows

| Client | Workflow |
| --- | --- |
| ChatGPT | Connect the workspace using OAuth. Ask the connector to locate the record and call `dc_download_attachment`. Ask for a clickable link and SHA-256, then open the link in your browser. |
| Claude | Use the OAuth connector in Claude or configure Streamable HTTP in Claude Code. Request a file link. For local stdio without a reachable download URL, use an external script to assemble and verify chunks. |
| Gemini | In a Gemini integration or host with remote MCP support, configure the Streamable HTTP endpoint and a records-read credential. Call metadata and download tools, then have the host fetch the URL as bytes and validate the SHA-256. |
| EvoMesh | Configure the tool runner to call the MCP endpoint. Pass the file link to its HTTP downloader and retain SHA-256 and length with the artifact. Use HTTP Range on retry, or assemble versioned chunks where an HTTP downloader is unavailable. |

Client support for rendering links, OAuth and raw HTTP fetching varies by host and version.
The Streamable HTTP tool calls are the same in all four workflows.

## Deployment and limits

Administrators can change the response policy under **MCP Connections → Deployment MCP
response policy**. The override applies across API and MCP processes within five seconds.
Saving the environment option clears it. The environment value `MCP_MAX_OUTPUT_BYTES`
defaults to 1,048,576 bytes. Set it to `0` or select **Use only server safety budget** to
remove the regular response limit. The setting `MCP_JSON_SAFETY_BYTES` still limits payload
admission to protect memory. The JSON-RPC envelope and client-specific limits may add
further constraints. Binary downloads use a separate path and do not enter the JSON response.

| Environment variable | Default | Scope |
| --- | ---: | --- |
| `MCP_JSON_SAFETY_BYTES` | 16,777,216 | Maximum tool JSON payload budget |
| `MCP_MAX_REQUEST_BYTES` | 1,048,576 | HTTP MCP request body or local stdio frame. OAuth POST has a 65,536-byte cap. |
| `MCP_OUTPUT_CONCURRENCY` | 4 | Concurrent MCP HTTP POSTs per process and tool work slots |
| `MCP_ATTACHMENT_MAX_BYTES` | 268,435,456 | Maximum original attachment size |
| `MCP_ATTACHMENT_CONCURRENCY` | 4 | Attachment reads/streams per API process |
| `MCP_DOWNLOAD_TTL_SECONDS` | 180 | Link lifetime, further bounded by the originating credential's expiry |

REST request, import, source-file and proxy limits still apply to their own operations.
The legacy configured source-file tools have their own bounded, Base64 source transfer
contract. Record attachments use dedicated tools and a separate binary stream. Stdio closes its input stream when a frame exceeds the configured request budget.
Deploy the API and MCP processes together and route `GET` and `HEAD` at
`/mcp/download/*` to the same MCP service. Proxy access logs should redact this path's
credential segment. Configure proxies to allow large streamed responses and HTTP Range.

Links are opaque Redis-backed capabilities bound to one field and record version. On use,
Data Collector checks the originating key or OAuth revocation, current workspace membership
and collection policy, then serves a private, non-cacheable response. Redis outages can make
links unavailable. Authenticated chunk reads remain available. Link creation, chunk reads
and download starts are audited without URL secrets or document contents.

## Storage compatibility

Data Collector reads a legacy Base64 string, data URI, BSON binary, or object containing
`content_base64` or `base64` in place. Inline Base64 uses one projected MongoDB field at
a time and is decoded in blocks. Versioned chunks of unwrapped Base64 use a MongoDB substring
projection after the checksum is cached. MongoDB's 16 MiB BSON document limit also bounds the
projected inline value. No migration or rewrite of stored records is required.

For files larger than BSON permits, new records can reference a file in the managed MongoDB
GridFS bucket as `{"storage":"gridfs","file_id":"<ObjectId>"}`. The GridFS file must
already have metadata for `workspace_id`, `project_id`, `collection_id`, `record_id`
and `field`, matching the owning record and path exactly. Optional GridFS metadata includes
`mime_type`. Treat files as immutable and change the record version when replacing a
reference. An ingestion process that already writes GridFS can populate this reference.
This change does not add a GridFS upload UI. Files are read in bounded blocks, and the
first access computes and temporarily caches the original SHA-256. Existing inline
files do not need a GridFS reference.
