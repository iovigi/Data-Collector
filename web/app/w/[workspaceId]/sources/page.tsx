import React, { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AppShell } from "@/components/layout/AppShell";
import { SourceIndexes } from "@/components/SourceIndexes";
import { Badge, Button, Card, EmptyState, ErrorState, Input, Modal, PageHeader, Select } from "@/components/ui/primitives";
import { apiFetch } from "@/lib/api/client";
import type { WorkspaceCapabilities } from "@/lib/api/types";
import { useParams } from "@/lib/router";

const kinds = {
  postgresql: "PostgreSQL", mysql: "MySQL", sqlserver: "SQL Server", mongodb: "MongoDB",
  local_file: "Local server file", azure_blob: "Azure Blob Storage", google_drive: "Google Drive",
};
type Kind = keyof typeof kinds;
type Source = {
  id: string; name: string; kind: Kind | "custom"; row_writes: boolean; file_read: boolean; file_create: boolean;
} & Record<string, unknown>;

const fieldsByKind: Record<Kind, Array<[string, string, boolean?]>> = {
  postgresql: [["db_schema", "Schema"], ["table", "Table", true], ["key", "Pagination key", true], ["provision_database", "Database to create"]],
  mysql: [["db_schema", "Database", true], ["table", "Table", true], ["key", "Pagination key", true], ["provision_database", "Database to create"]],
  sqlserver: [["db_schema", "Schema"], ["table", "Table", true], ["key", "Pagination key", true], ["provision_database", "Database to create"]],
  mongodb: [["database", "Database", true], ["collection", "Collection", true]],
  local_file: [["path", "Workspace-relative path", true]],
  azure_blob: [["container", "Container", true], ["blob", "Blob path", true]],
  google_drive: [["file_id", "File ID"], ["folder_id", "Upload folder ID"]],
};
const sql = ["postgresql", "mysql", "sqlserver"];
const file = ["local_file", "azure_blob", "google_drive"];
const sqlSecrets: Array<[string, string]> = [
  ["dsn_env", "Read credentials"], ["write_dsn_env", "Write credentials"], ["admin_dsn_env", "Database administration credentials"],
];

function credentialFields(kind: Kind): Array<[string, string]> {
  if (sql.includes(kind)) return sqlSecrets;
  if (kind === "mongodb") return [["uri_env", "Read URI"], ["write_uri_env", "Write URI"]];
  if (kind === "azure_blob") return [["connection_env", "Azure connection string"]];
  if (kind === "google_drive") return [["credentials_env", "Service account JSON"]];
  return [];
}

export default function SourcesPage() {
  const { workspaceId } = useParams<{ workspaceId: string }>();
  return <WorkspaceSources key={workspaceId} workspace={workspaceId} />;
}

function WorkspaceSources({ workspace }: { workspace: string }) {
  const client = useQueryClient();
  const key = ["workspace-sources", workspace];
  const base = `/workspaces/${workspace}/sources`;
  const [editing, setEditing] = useState<Source | "new" | null>(null);
  const [indexSource, setIndexSource] = useState<Source | null>(null);
  const [opened, setOpened] = useState<Source | null>(null);
  const [resetting, setResetting] = useState<Source | null>(null);
  const query = useQuery({ queryKey: key, queryFn: () => apiFetch<{ items: Source[] }>(base) });
  const capabilities = useQuery({
    queryKey: ["capabilities", workspace],
    queryFn: () => apiFetch<WorkspaceCapabilities>(`/workspaces/${workspace}/capabilities`),
  });
  const mongo = useQuery({
    queryKey: ["deployment-mongodb"],
    queryFn: () => apiFetch<{ overridden: boolean; restart_required: boolean }>("/deployment/mongodb"),
    retry: false,
  });
  const manager = capabilities.data?.scopes?.includes("sources:manage");
  const writer = capabilities.data?.features.can_write_records;
  function refreshed() {
    void client.invalidateQueries({ queryKey: key });
    void client.invalidateQueries({ queryKey: ["pipeline-sources", workspace] });
    void client.invalidateQueries({ queryKey: ["collection-source-options", workspace] });
    void client.invalidateQueries({ queryKey: ["collection-source", workspace] });
  }
  const reset = useMutation({
    mutationFn: (id: string) => apiFetch<void>(`${base}/${id}`, { method: "DELETE" }),
    onSuccess: () => { setResetting(null); refreshed(); },
  });

  return (
    <AppShell workspaceId={workspace}>
      <PageHeader title="Data sources" actions={manager && <Button onClick={() => setEditing("new")}>Add source</Button>} />
      {mongo.data && <MongoSettings state={mongo.data} />}
      {query.isError && <ErrorState error={query.error} onRetry={() => query.refetch()} />}
      {query.isSuccess && !query.data.items.length && (
        <EmptyState title="No data sources" description="Connect a database or file provider to use it in this workspace." />
      )}
      <div className="grid gap-3 sm:grid-cols-2">
        {query.data?.items.map((source) => (
          <Card key={source.id}>
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0">
                <h2 className="break-words font-semibold">{source.name}</h2>
                <p className="break-all text-xs text-[hsl(var(--muted-foreground))]">{source.id}</p>
              </div>
              <Badge>{source.kind === "custom" ? "Custom" : kinds[source.kind]}</Badge>
            </div>
            <div className="mt-4 flex flex-wrap gap-2">
              <Button size="sm" variant="secondary" onClick={() => setOpened(source)}>Open</Button>
              {source.index_inspection === true && (
                <Button size="sm" variant="secondary" onClick={() => setIndexSource(source)}>Indexes</Button>
              )}
              {manager && source.kind !== "custom" && (
                <Button size="sm" variant="secondary" onClick={() => setEditing(source)}>Settings</Button>
              )}
              {manager && <Button size="sm" variant="ghost" onClick={() => { reset.reset(); setResetting(source); }}>Reset settings</Button>}
            </div>
          </Card>
        ))}
      </div>
      {editing && (
        <SourceEditor base={base} workspace={workspace} original={editing === "new" ? undefined : editing}
          onClose={() => setEditing(null)} onSaved={() => { setEditing(null); refreshed(); }} />
      )}
      {indexSource && <SourceIndexes path={`${base}/${indexSource.id}/indexes`} name={indexSource.name}
        kind={indexSource.kind} manager={Boolean(manager)} onClose={() => setIndexSource(null)} />}
      {opened && <SourceOperations base={base} source={opened} writable={Boolean(writer)} onClose={() => setOpened(null)} />}
      {resetting && (
        <Modal open onClose={() => setResetting(null)} title="Reset source settings">
          <p className="text-sm">Remove the local definition for {resetting.name}. An environment definition with the same ID will be used if available.</p>
          {reset.isError && <ErrorState error={reset.error} />}
          <div className="mt-4 flex justify-end gap-2">
            <Button variant="secondary" onClick={() => setResetting(null)}>Cancel</Button>
            <Button disabled={reset.isPending} onClick={() => reset.mutate(resetting.id)}>Reset settings</Button>
          </div>
        </Modal>
      )}
    </AppShell>
  );
}

function SourceEditor({ base, workspace, original, onClose, onSaved }: {
  base: string; workspace: string; original?: Source; onClose: () => void; onSaved: () => void;
}) {
  const [id, setId] = useState(original?.id ?? "");
  const [kind, setKind] = useState<Kind>(original?.kind && original.kind !== "custom" ? original.kind : "postgresql");
  const [name, setName] = useState(original?.name ?? "");
  const [values, setValues] = useState<Record<string, unknown>>(original ?? {});
  const [credentials, setCredentials] = useState<Record<string, string>>({});
  const put = useMutation({
    mutationFn: () => {
      const definition: Record<string, unknown> = { kind, name: name.trim() };
      for (const [key] of fieldsByKind[kind]) {
        const value = values[key];
        if (typeof value === "string" && value.trim()) definition[key] = value.trim();
      }
      if (sql.includes(kind)) {
        definition.key_type = values.key_type ?? "integer";
      }
      if (sql.includes(kind) || kind === "mongodb") definition.allow_schema_changes = Boolean(values.allow_schema_changes);
      if (kind === "mongodb") definition.id_type = values.id_type ?? "object_id";
      if (file.includes(kind)) definition.format = values.format ?? "csv";
      if (kind === "local_file" || kind === "azure_blob") definition.writable = Boolean(values.writable);
      return apiFetch(`${base}/${id}`, { method: "PUT", body: { definition, credentials } });
    },
    onSuccess: onSaved,
  });
  function set(key: string, value: unknown) { setValues((before) => ({ ...before, [key]: value })); }

  return (
    <Modal open onClose={onClose} title={original ? "Source settings" : "Add data source"}>
      <form className="grid gap-3" onSubmit={(event) => { event.preventDefault(); put.mutate(); }}>
        <label className="grid gap-1 text-sm">Source ID
          <Input required disabled={Boolean(original)} pattern="[a-z0-9][a-z0-9_\-]{0,62}" value={id} onChange={(event) => setId(event.target.value)} />
        </label>
        <label className="grid gap-1 text-sm">Display name
          <Input required maxLength={120} value={name} onChange={(event) => setName(event.target.value)} />
        </label>
        <label className="grid gap-1 text-sm">Provider
          <Select aria-label="Provider" value={kind} onChange={(event) => {
            setKind(event.target.value as Kind); setValues({}); setCredentials({});
          }}>
            {Object.entries(kinds).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </Select>
        </label>
        {fieldsByKind[kind].map(([key, label, required]) => (
          <label className="grid gap-1 text-sm" key={key}>{label}
            <Input required={required} value={String(values[key] ?? "")} onChange={(event) => set(key, event.target.value)}
              placeholder={key === "path" ? `${workspace}/data.csv` : undefined} />
          </label>
        ))}
        {sql.includes(kind) && (
          <>
            <label className="grid gap-1 text-sm">Key type
              <Select aria-label="Key type" value={String(values.key_type ?? "integer")} onChange={(event) => set("key_type", event.target.value)}>
                {["integer", "text", "uuid"].map((value) => <option key={value}>{value}</option>)}
              </Select>
            </label>
          </>
        )}
        {(sql.includes(kind) || kind === "mongodb") && (
          <label className="flex gap-2 text-sm"><input type="checkbox" checked={Boolean(values.allow_schema_changes)}
            onChange={(event) => set("allow_schema_changes", event.target.checked)} />Allow schema changes</label>
        )}
        {kind === "mongodb" && (
          <label className="grid gap-1 text-sm">ID type
            <Select aria-label="ID type" value={String(values.id_type ?? "object_id")} onChange={(event) => set("id_type", event.target.value)}>
              {["object_id", "integer", "text"].map((value) => <option key={value}>{value}</option>)}
            </Select>
          </label>
        )}
        {file.includes(kind) && (
          <label className="grid gap-1 text-sm">Record format
            <Select aria-label="Record format" value={String(values.format ?? "csv")} onChange={(event) => set("format", event.target.value)}>
              {["csv", "json", "jsonl", "ndjson"].map((value) => <option key={value}>{value}</option>)}
            </Select>
          </label>
        )}
        {(kind === "local_file" || kind === "azure_blob") && (
          <label className="flex gap-2 text-sm"><input type="checkbox" checked={Boolean(values.writable)}
            onChange={(event) => set("writable", event.target.checked)} />Allow creation of new files</label>
        )}
        {credentialFields(kind).length > 0 && original && (
          <p className="text-xs text-[hsl(var(--muted-foreground))]">Leave credentials blank to keep stored credentials for this provider.</p>
        )}
        {credentialFields(kind).map(([key, label]) => (
          <label className="grid gap-1 text-sm" key={key}>{label}
            <Input type="password" autoComplete="new-password" maxLength={16000} value={credentials[key] ?? ""}
              onChange={(event) => {
                const value = event.target.value;
                setCredentials((before) => {
                  const next = { ...before };
                  if (value) next[key] = value;
                  else delete next[key];
                  return next;
                });
              }} />
          </label>
        ))}
        {put.isError && <ErrorState error={put.error} />}
        <div className="flex justify-end gap-2">
          <Button type="button" variant="secondary" onClick={onClose}>Cancel</Button>
          <Button type="submit" disabled={put.isPending}>Save source</Button>
        </div>
      </form>
    </Modal>
  );
}

function MongoSettings({ state }: { state: { overridden: boolean; restart_required: boolean } }) {
  const [open, setOpen] = useState(false);
  const [uri, setUri] = useState("");
  const client = useQueryClient();
  const update = useMutation({
    mutationFn: (value: string | null) => apiFetch("/deployment/mongodb", { method: "PUT", body: { uri: value } }),
    onSuccess: () => { setOpen(false); setUri(""); void client.invalidateQueries({ queryKey: ["deployment-mongodb"] }); },
  });
  return (
    <Card className="mb-4 flex flex-wrap items-center justify-between gap-3">
      <div>
        <h2 className="font-semibold">Managed MongoDB connection</h2>
        <p className="text-sm text-[hsl(var(--muted-foreground))]">
          {state.restart_required ? "Restart the API, MCP server and worker to apply the staged connection."
            : state.overridden ? "Using the saved connection." : "Using the environment connection."}
        </p>
      </div>
      <Button variant="secondary" onClick={() => { update.reset(); setOpen(true); }}>Change managed connection</Button>
      <Modal open={open} onClose={() => setOpen(false)} title="Managed MongoDB connection">
        <form className="grid gap-3" onSubmit={(event) => { event.preventDefault(); update.mutate(uri.trim()); }}>
          <p className="text-sm">The new URI must reach the same MongoDB server. The change takes effect after restart.</p>
          <label className="grid gap-1 text-sm">MongoDB URI
            <Input type="password" required value={uri} onChange={(event) => setUri(event.target.value)} autoComplete="new-password" />
          </label>
          {update.isError && <ErrorState error={update.error} />}
          <div className="flex flex-wrap justify-end gap-2">
            {state.overridden && <Button type="button" variant="secondary" disabled={update.isPending} onClick={() => update.mutate(null)}>Use environment</Button>}
            <Button type="submit" disabled={update.isPending}>Validate and stage</Button>
          </div>
        </form>
      </Modal>
    </Card>
  );
}

function SourceOperations({ base, source, writable, onClose }: {
  base: string; source: Source; writable: boolean; onClose: () => void;
}) {
  const [rows, setRows] = useState("[]");
  const [cursor, setCursor] = useState<string | null>(null);
  const [selected, setSelected] = useState<File | null>(null);
  const path = `${base}/${source.id}`;
  const read = useMutation({
    mutationFn: (next: string | null) => apiFetch<{ items: unknown[]; next_cursor: string | null }>(
      `${path}/rows${next ? `?cursor=${encodeURIComponent(next)}` : ""}`
    ),
    onSuccess: (result) => setCursor(result.next_cursor),
  });
  const append = useMutation({
    mutationFn: () => apiFetch<{ inserted: number }>(`${path}/rows`, { method: "POST", body: { rows: JSON.parse(rows) } }),
  });
  const download = useMutation({
    mutationFn: () => apiFetch<{ content_base64: string }>(`${path}/file`),
    onSuccess: ({ content_base64 }) => {
      const bytes = Uint8Array.from(atob(content_base64), (character) => character.charCodeAt(0));
      const url = URL.createObjectURL(new Blob([bytes]));
      const link = document.createElement("a");
      link.href = url;
      link.download = String(source.path ?? source.blob ?? source.id).split(/[\\/]/).at(-1) ?? source.id;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    },
  });
  const upload = useMutation({
    mutationFn: async () => {
      if (!selected || selected.size > 524288) throw new Error("Choose a file up to 512 KiB.");
      const bytes = new Uint8Array(await selected.arrayBuffer());
      const content = btoa(Array.from(bytes, (byte) => String.fromCharCode(byte)).join(""));
      return apiFetch<{ file: string }>(`${path}/file`, {
        method: "POST", body: { name: selected.name, content_base64: content },
      });
    },
  });
  return (
    <Modal open onClose={onClose} title={source.name}>
      <div className="grid gap-3">
        <div className="flex flex-wrap gap-2">
          {(source.kind !== "google_drive" || source.file_read) && <Button size="sm" variant="secondary" disabled={read.isPending} onClick={() => read.mutate(null)}>Read records</Button>}
          {cursor && <Button size="sm" variant="secondary" disabled={read.isPending} onClick={() => read.mutate(cursor)}>Next page</Button>}
          {source.file_read && <Button size="sm" variant="secondary" disabled={download.isPending} onClick={() => download.mutate()}>Download file</Button>}
        </div>
        {read.data && <pre className="max-h-52 overflow-auto rounded border p-2 text-xs">{JSON.stringify(read.data.items, null, 2)}</pre>}
        {writable && source.row_writes && (
          <>
            <label className="grid gap-1 text-sm">Rows to append
              <textarea rows={4} className="rounded border p-2 font-mono text-sm" value={rows} onChange={(event) => setRows(event.target.value)} />
            </label>
            <Button size="sm" disabled={append.isPending} onClick={() => append.mutate()}>Append rows</Button>
          </>
        )}
        {writable && source.file_create && (
          <>
            <Input aria-label="File to upload" type="file" onChange={(event) => setSelected(event.target.files?.[0] ?? null)} />
            <Button size="sm" disabled={!selected || upload.isPending} onClick={() => upload.mutate()}>Create file</Button>
          </>
        )}
        {append.data && <p className="text-sm" role="status">{append.data.inserted} rows inserted</p>}
        {upload.data && <p className="break-all text-sm" role="status">Created {upload.data.file}</p>}
        {[read.error, append.error, download.error, upload.error].filter(Boolean).map((error, index) => <ErrorState key={index} error={error} />)}
      </div>
    </Modal>
  );
}
