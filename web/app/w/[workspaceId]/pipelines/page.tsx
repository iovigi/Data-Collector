import React, { useCallback, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AppShell } from "@/components/layout/AppShell";
import { Badge, Button, Card, EmptyState, ErrorState, Input, PageHeader, Select } from "@/components/ui/primitives";
import { apiFetch } from "@/lib/api/client";
import type { JobItem } from "@/lib/api/types";
import { Link, useParams, useSearchParams } from "@/lib/router";

interface Source {
  id: string;
  name: string;
  kind: string;
  writable: boolean;
  schema_changes: boolean;
  database_creation: boolean;
}

interface Pipeline {
  id: string;
  definition: {
    name: string;
    source_id: string | null;
    collection_id: string | null;
    target_id: string;
    batch_size: number;
    fields: Record<string, string>;
  };
  last_job_id?: string;
  last_applied_job_id?: string;
}

const editorClass = "w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] p-2 font-mono text-sm";
const sourceLabels: Record<string, string> = {
  local_file: "Local file", azure_blob: "Azure Blob Storage", google_drive: "Google Drive",
  postgresql: "PostgreSQL", mysql: "MySQL", sqlserver: "SQL Server", mongodb: "MongoDB", custom: "Custom",
};

export default function PipelinesPage() {
  const { workspaceId } = useParams<{ workspaceId: string }>();
  return <WorkspacePipelines key={workspaceId} wid={workspaceId} />;
}

function WorkspacePipelines({ wid }: { wid: string }) {
  const client = useQueryClient();
  const base = `/workspaces/${wid}`;
  const key = ["pipelines", wid];
  const refresh = useCallback(() => { void client.invalidateQueries({ queryKey: ["pipelines", wid] }); }, [client, wid]);
  const sources = useQuery({
    queryKey: ["pipeline-sources", wid],
    queryFn: () => apiFetch<{ items: Source[] }>(`${base}/data-sources`),
  });
  const pipelines = useQuery({
    queryKey: key,
    queryFn: () => apiFetch<{ items: Pipeline[] }>(`${base}/pipelines`),
  });
  const options = sources.data?.items ?? [];
  const names = new Map(options.map((item) => [item.id, item.name]));

  return (
    <AppShell workspaceId={wid}>
      <PageHeader title="Data pipelines" actions={<Link href={`/w/${wid}/jobs`} className="text-sm underline">Jobs</Link>} />
      {sources.isError && <ErrorState error={sources.error} onRetry={() => sources.refetch()} />}
      {pipelines.isError && <ErrorState error={pipelines.error} onRetry={() => pipelines.refetch()} />}
      {sources.isSuccess && (
        <>
          <div className="mb-5 grid items-start gap-4 lg:grid-cols-2">
            <PipelineForm base={base} options={options} onSave={refresh} />
            <SchemaForm base={base} options={options} />
          </div>
          <h2 className="mb-3 text-lg font-semibold">Saved pipelines</h2>
          {pipelines.isSuccess && pipelines.data.items.length === 0 && (
            <EmptyState title="No pipelines yet" description="Save an input, destination and field mapping to run a batch." />
          )}
          <div className="grid gap-3">
            {pipelines.data?.items.map((pipeline) => (
              <PipelineCard
                key={pipeline.id}
                base={base}
                pipeline={pipeline}
                inputName={pipeline.definition.source_id
                  ? names.get(pipeline.definition.source_id) ?? pipeline.definition.source_id
                  : "Stored MongoDB collection"}
                targetName={names.get(pipeline.definition.target_id) ?? pipeline.definition.target_id}
                onRefresh={refresh}
              />
            ))}
          </div>
        </>
      )}
    </AppShell>
  );
}

function PipelineForm({ base, options, onSave }: { base: string; options: Source[]; onSave: () => void }) {
  const params = useSearchParams();
  const [name, setName] = useState("");
  const [input, setInput] = useState("");
  const [collectionId, setCollectionId] = useState(params.get("collection") ?? "");
  const [target, setTarget] = useState("");
  const [batchSize, setBatchSize] = useState(100);
  const [fields, setFields] = useState(JSON.stringify({ id: "@id", name: "name" }, null, 2));
  const destinations = options.filter((item) => item.writable && item.id !== input);
  const create = useMutation({
    mutationFn: () => apiFetch<Pipeline>(`${base}/pipelines`, {
      method: "POST",
      body: {
        name: name.trim(),
        source_id: input || null,
        collection_id: input ? null : collectionId.trim(),
        target_id: target,
        batch_size: batchSize,
        fields: JSON.parse(fields),
      },
    }),
    onSuccess: () => { setName(""); onSave(); },
  });
  return (
    <Card>
      <h2 className="mb-3 font-semibold">New pipeline</h2>
      {options.every((item) => !item.writable) ? (
        <p className="text-sm text-[hsl(var(--muted-foreground))]">This workspace has no writable destinations.</p>
      ) : (
        <form className="grid gap-3" onSubmit={(event) => { event.preventDefault(); create.mutate(); }}>
          <label className="grid gap-1 text-sm">Name
            <Input required maxLength={120} value={name} onChange={(event) => setName(event.target.value)} />
          </label>
          <label className="grid gap-1 text-sm">Input
            <Select aria-label="Input" value={input} onChange={(event) => {
              setInput(event.target.value);
              if (event.target.value === target) setTarget("");
            }}>
              <option value="">Stored MongoDB collection</option>
              {options.map((item) => (
                <option key={item.id} value={item.id}>{item.name} · {sourceLabels[item.kind] ?? item.kind}</option>
              ))}
            </Select>
          </label>
          {!input && (
            <label className="grid gap-1 text-sm">Collection ID
              <Input required pattern="[a-f0-9]{24}" value={collectionId} onChange={(event) => setCollectionId(event.target.value)} />
            </label>
          )}
          <label className="grid gap-1 text-sm">Destination
            <Select aria-label="Destination" required value={target} onChange={(event) => setTarget(event.target.value)}>
              <option value="">Select a destination</option>
              {destinations.map((item) => (
                <option key={item.id} value={item.id}>{item.name} · {sourceLabels[item.kind] ?? item.kind}</option>
              ))}
            </Select>
          </label>
          <label className="grid gap-1 text-sm">Rows per batch
            <Input required type="number" min={1} max={1000} value={batchSize} onChange={(event) => setBatchSize(Number(event.target.value))} />
          </label>
          <label className="grid gap-1 text-sm">Field mapping
            <textarea aria-label="Field mapping" required rows={4} className={editorClass} value={fields} onChange={(event) => setFields(event.target.value)} />
            <span className="text-xs text-[hsl(var(--muted-foreground))]">Map destination columns to input fields. Stored records expose @id and @created_at.</span>
          </label>
          {create.isError && <ErrorState error={create.error} />}
          <Button type="submit" className="justify-self-start" disabled={create.isPending}>Save pipeline</Button>
        </form>
      )}
    </Card>
  );
}

function PipelineCard({
  base, pipeline, inputName, targetName, onRefresh,
}: {
  base: string;
  pipeline: Pipeline;
  inputName: string;
  targetName: string;
  onRefresh: () => void;
}) {
  const client = useQueryClient();
  const current = useQuery({
    queryKey: ["pipeline-job", pipeline.last_job_id],
    queryFn: () => apiFetch<JobItem>(`/jobs/${pipeline.last_job_id}`),
    enabled: Boolean(pipeline.last_job_id),
    refetchInterval: (query) => {
      const state = query.state.data?.state;
      return state === "queued" || state === "running" ? 2500 : false;
    },
  });
  const applied = useQuery({
    queryKey: ["pipeline-job", pipeline.last_applied_job_id],
    queryFn: () => apiFetch<JobItem>(`/jobs/${pipeline.last_applied_job_id}`),
    enabled: Boolean(pipeline.last_applied_job_id),
  });
  const cursor = applied.data?.output_ref?.next_cursor;
  const complete = applied.isSuccess && typeof cursor !== "string";
  const busy = current.data?.state === "queued" || current.data?.state === "running";
  const run = useMutation({
    mutationFn: (dryRun: boolean) => apiFetch<JobItem>(`${base}/pipelines/${pipeline.id}/runs`, {
      method: "POST",
      body: { dry_run: dryRun, cursor: typeof cursor === "string" ? cursor : null },
    }),
    onSuccess: (job) => {
      client.setQueryData(["pipeline-job", job.id], job);
      onRefresh();
    },
  });
  const finished = current.data?.state === "completed";
  React.useEffect(() => {
    if (finished && current.data?.id !== pipeline.last_applied_job_id && current.data?.params.dry_run === false) onRefresh();
  }, [finished, current.data, pipeline.last_applied_job_id, onRefresh]);
  const disabled = busy || run.isPending || complete || current.isLoading || applied.isLoading;
  const fileName = current.data?.output_ref?.file_name;
  return (
    <Card>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="font-semibold">{pipeline.definition.name}</h3>
          <p className="text-sm text-[hsl(var(--muted-foreground))]">{inputName} → {targetName}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {current.data && <Badge>{current.data.state}</Badge>}
          <Button size="sm" variant="secondary" disabled={disabled} onClick={() => run.mutate(true)}>Dry run</Button>
          <Button size="sm" disabled={disabled} onClick={() => run.mutate(false)}>
            {applied.isSuccess ? "Run next batch" : "Run first batch"}
          </Button>
        </div>
      </div>
      {complete && <p className="mt-2 text-sm">Input reached the end.</p>}
      {finished && (
        <p className="mt-2 text-sm" role="status">
          {current.data?.params.dry_run ? "Rows validated" : "Rows transferred"} {current.data?.progress.succeeded ?? 0}
          {typeof fileName === "string" && <span className="ml-2 break-all font-mono">{fileName}</span>}
        </p>
      )}
      {current.data?.error_summary && <p className="mt-2 text-sm text-[hsl(var(--destructive))]">{current.data.error_summary}</p>}
      {run.isError && <ErrorState error={run.error} />}
      {(current.isError || applied.isError) && (
        <ErrorState error={current.error ?? applied.error} onRetry={() => { void current.refetch(); if (pipeline.last_applied_job_id) void applied.refetch(); }} />
      )}
    </Card>
  );
}

function SchemaForm({ base, options }: { base: string; options: Source[] }) {
  const eligible = options.filter((item) => item.schema_changes);
  const [id, setId] = useState("");
  const [operation, setOperation] = useState("create_table");
  const [columns, setColumns] = useState('[{"name":"id","type":"integer"},{"name":"name","type":"text"}]');
  const [relationships, setRelationships] = useState("[]");
  const [preview, setPreview] = useState<string | null>(null);
  const selected = eligible.find((item) => item.id === id);
  const submit = useMutation({
    mutationFn: (apply: boolean) => apiFetch<{ statement: string; applied: boolean }>(`${base}/data-sources/${id}/schema`, {
      method: "POST",
      body: {
        operation, apply,
        columns: operation === "create_table" ? JSON.parse(columns) : [],
        foreign_keys: operation !== "create_database" ? JSON.parse(relationships) : [],
      },
    }),
    onSuccess: (result) => setPreview(result.applied ? null : result.statement),
  });
  return (
    <Card>
      <h2 className="mb-3 font-semibold">Database schema</h2>
      {eligible.length === 0 ? (
        <p className="text-sm text-[hsl(var(--muted-foreground))]">This workspace has no destinations with schema permissions.</p>
      ) : (
        <form className="grid gap-3" onSubmit={(event) => { event.preventDefault(); submit.mutate(false); }}>
          <fieldset disabled={submit.isPending} className="grid gap-3">
          <label className="grid gap-1 text-sm">SQL source
            <Select aria-label="SQL source" required value={id} onChange={(event) => { setId(event.target.value); setOperation("create_table"); setPreview(null); }}>
              <option value="">Select a SQL source</option>
              {eligible.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
            </Select>
          </label>
          <label className="grid gap-1 text-sm">Operation
            <Select aria-label="Operation" value={operation} onChange={(event) => { setOperation(event.target.value); setPreview(null); }}>
              <option value="create_table">Create table</option>
              <option value="add_foreign_key">Add relationship</option>
              {selected?.database_creation && <option value="create_database">Create database</option>}
            </Select>
          </label>
          {operation === "create_table" && (
            <label className="grid gap-1 text-sm">Columns
              <textarea aria-label="Columns" className={editorClass} rows={3} value={columns} onChange={(event) => { setColumns(event.target.value); setPreview(null); }} />
            </label>
          )}
          {operation !== "create_database" && (
            <label className="grid gap-1 text-sm">Relationships
              <textarea aria-label="Relationships" className={editorClass} rows={3} value={relationships} onChange={(event) => { setRelationships(event.target.value); setPreview(null); }} />
              <span className="text-xs text-[hsl(var(--muted-foreground))]">Use column, references_table and references_column for each foreign key.</span>
            </label>
          )}
          </fieldset>
          {preview && <pre className="overflow-auto rounded border border-[hsl(var(--border))] p-3 text-xs whitespace-pre-wrap">{preview}</pre>}
          {submit.isError && <ErrorState error={submit.error} />}
          {submit.data?.applied && <p className="text-sm" role="status">Schema change applied.</p>}
          <div className="flex flex-wrap gap-2">
            <Button type="submit" variant="secondary" disabled={!selected || submit.isPending}>Preview SQL</Button>
            {preview && <Button type="button" disabled={submit.isPending} onClick={() => submit.mutate(true)}>Apply schema change</Button>}
          </div>
        </form>
      )}
    </Card>
  );
}
