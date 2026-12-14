import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AppShell } from "@/components/layout/AppShell";
import { Badge, Button, Card, ErrorState, Input, Modal, PageHeader, Select } from "@/components/ui/primitives";
import { apiFetch } from "@/lib/api/client";
import type { Collection, WorkspaceCapabilities } from "@/lib/api/types";
import { Link, useParams } from "@/lib/router";

type Key = { field: string; direction: "asc" | "desc" };
type PhysicalKey = { field: string; direction: number | string };
type IndexItem = {
  name: string;
  keys: PhysicalKey[];
  scope: "shared" | "active_collection";
  can_drop: boolean;
  hidden: boolean;
  unique: boolean;
};
type Catalog = { items: IndexItem[]; physical_collection: string };
type Stats = {
  items: (IndexItem & { size_bytes: number | null; usage: { ops: number; since: string }[] | null })[];
  unavailable_metrics: string[];
};
type Plan = {
  COLLSCAN: boolean | null;
  IXSCAN: boolean | null;
  blocking_sort: boolean | null;
  timed_out: boolean;
  max_time_ms: number;
  stages: { stage: string; depth: number; indexName?: string }[];
  indexes_used: string[];
  executionTimeMillis: number | null;
  totalDocsExamined: number | null;
  totalKeysExamined: number | null;
  nReturned: number | null;
};
type Candidate = {
  keys: Key[];
  status: "covered" | "candidate";
  reason: string;
  existing_indexes: string[];
};
type Diagnosis = { plan: Plan; recommendations?: Candidate[]; notes?: string[] };
type Change = { operation: "create"; keys: Key[]; name: string } | { operation: "drop"; name: string };
type ChangeResult = {
  name: string;
  confirmation_token: string;
  expires_in_seconds: number;
  keys?: PhysicalKey[];
  partial_filter?: Record<string, unknown>;
};

const initialKeys: Key[] = [{ field: "", direction: "asc" }];
const num = (value: number | null | undefined) => value == null ? "—" : value.toLocaleString();
const flag = (value: boolean | null) => value == null ? "—" : value ? "Yes" : "No";
const keysLabel = (keys: PhysicalKey[]) =>
  keys.map(({ field, direction }) => field + " " + (direction === 1 ? "↑" : direction === -1 ? "↓" : direction)).join(", ");

export default function CollectionIndexesPage() {
  const { workspaceId: wid, collectionId: cid } = useParams<{ workspaceId: string; collectionId: string }>();
  return <AppShell workspaceId={wid}><IndexManagement key={cid} wid={wid} cid={cid} /></AppShell>;
}

function IndexManagement({ wid, cid }: { wid?: string; cid?: string }) {
  const path = `/collections/${cid}/indexes`;
  const client = useQueryClient();
  const catalogKey = ["record-indexes", cid];
  const statsKey = ["record-index-stats", cid];
  const [keys, setKeys] = useState<Key[]>(initialKeys);
  const [name, setName] = useState("records");
  const [preview, setPreview] = useState<{ change: Change; result: ChangeResult } | null>(null);
  const [confirmName, setConfirmName] = useState("");
  const [notice, setNotice] = useState("");
  const [query, setQuery] = useState(JSON.stringify({
    sort: [{ field: "created_at", direction: "desc" }], limit: 25,
  }, null, 2));
  const [executionStats, setExecutionStats] = useState(false);
  const collection = useQuery({
    queryKey: ["collection", wid, cid],
    queryFn: () => apiFetch<Collection>(`/collections/${cid}`),
  });
  const caps = useQuery({
    queryKey: ["capabilities", wid],
    queryFn: () => apiFetch<WorkspaceCapabilities>(`/workspaces/${wid}/capabilities`),
  });
  const catalog = useQuery({ queryKey: catalogKey, queryFn: () => apiFetch<Catalog>(path) });
  const stats = useQuery({ queryKey: statsKey, queryFn: () => apiFetch<Stats>(path + "/stats"), enabled: false });
  const canManage = caps.data?.scopes.includes("indexes:manage") ?? false;

  const changeIndex = useMutation({
    mutationFn: ({ change, result }: { change: Change; result?: ChangeResult }) => {
      const body = change.operation === "create"
        ? { name: change.name, keys: change.keys }
        : { name: change.name };
      return apiFetch<ChangeResult>(path + (change.operation === "drop" ? "/drop" : ""), {
        method: "POST",
        body: { ...body, dry_run: !result, confirmation_token: result?.confirmation_token,
          confirm_name: change.operation === "drop" && result ? confirmName : undefined },
      });
    },
    onSuccess: (result, args) => {
      if (args.result) {
        setPreview(null);
        setNotice(args.change.operation === "create" ? "Index created." : "Index removed.");
      } else {
        setConfirmName("");
        setPreview({ change: args.change, result });
      }
    },
    onSettled: (_result, _error, args) => {
      if (args.result) {
        void client.invalidateQueries({ queryKey: catalogKey });
        if (stats.data) void stats.refetch();
      }
    },
  });

  const diagnose = useMutation({
    mutationFn: async (method: "explain" | "recommend") => {
      const parsed: unknown = JSON.parse(query);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        throw new Error("Enter a JSON object with the search options.");
      }
      const result = await apiFetch<Plan | Diagnosis>(path + "/" + method, {
        method: "POST", body: { ...parsed, execution_stats: executionStats },
      });
      return "plan" in result ? result : { plan: result };
    },
  });

  function previewChange(change: Change) {
    setNotice("");
    changeIndex.mutate({ change });
  }

  return (
    <>
      <PageHeader title="Index Management" subtitle={collection.data?.slug}
        actions={<Link className="text-sm underline" href={`/w/${wid}/collections/${cid}/data`}>Data Explorer</Link>} />
      <div className="space-y-4">
        {catalog.isPending && <p role="status">Loading indexes…</p>}
        {catalog.isError && <ErrorState error={catalog.error} onRetry={() => void catalog.refetch()} />}
        {notice && <p role="status">{notice}</p>}
        {catalog.data && <>
          <Card className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h2 className="font-semibold">Physical indexes · {catalog.data.physical_collection}</h2>
              <Button variant="secondary" disabled={stats.isFetching} onClick={() => void stats.refetch()}>
                {stats.isFetching ? "Loading statistics…" : "Load index statistics"}
              </Button>
            </div>
            {stats.isError && <ErrorState error={stats.error} />}
            {!!stats.data?.unavailable_metrics.length && <p role="status" className="text-sm">
              MongoDB did not provide {stats.data.unavailable_metrics.join(", ")}.
            </p>}
            <div className="overflow-x-auto">
              <table className="w-full text-left text-sm">
                <thead><tr>
                  <th scope="col" className="p-2">Name</th><th scope="col" className="p-2">Keys</th>
                  <th scope="col" className="p-2">Scope</th><th scope="col" className="p-2">Size (bytes)</th>
                  <th scope="col" className="p-2">Uses by node</th><th scope="col" className="p-2">Actions</th>
                </tr></thead>
                <tbody>
                  {catalog.data.items.map((index) => {
                    const metrics = stats.data?.items.find((item) => item.name === index.name);
                    return <tr key={index.name} className="border-t border-[hsl(var(--border))] align-top">
                      <td className="max-w-72 break-all p-2">{index.name}</td>
                      <td className="min-w-32 p-2">{keysLabel(index.keys)}</td>
                      <td className="space-y-1 p-2">
                        <Badge>{index.scope === "shared" ? "Shared" : "Active records"}</Badge>
                        {index.unique && <Badge>Unique</Badge>}
                        {index.hidden && <Badge>Hidden</Badge>}
                      </td>
                      <td className="whitespace-nowrap p-2">{num(metrics?.size_bytes)}</td>
                      <td className="min-w-32 p-2">{metrics?.usage?.map((row, i) =>
                        <div key={i}>{num(row.ops)}{row.since && <div className="text-xs">Since {new Date(row.since).toLocaleString()}</div>}</div>) ?? "—"}</td>
                      <td className="p-2">{canManage && index.can_drop
                        ? <Button size="sm" variant="ghost" disabled={changeIndex.isPending}
                          onClick={() => previewChange({ operation: "drop", name: index.name })}>Remove</Button>
                        : index.can_drop ? "—" : <Badge>Protected</Badge>}</td>
                    </tr>;
                  })}
                </tbody>
              </table>
            </div>
            {stats.data && <p className="text-xs text-[hsl(var(--muted-foreground))]">
              Size and usage are available for collection-scoped indexes. Usage counts apply to the reporting nodes.
            </p>}
          </Card>

          {canManage && <Card className="space-y-3">
            <h2 className="font-semibold">Create index</h2>
            <form className="space-y-3" onSubmit={(event) => {
              event.preventDefault();
              previewChange({ operation: "create", name, keys });
            }}>
              <label className="grid max-w-sm gap-1 text-sm">Index name prefix
                <Input value={name} onChange={(event) => setName(event.target.value)} required pattern="[a-zA-Z0-9_\-]+" maxLength={48} />
              </label>
              <fieldset className="space-y-2">
                <legend className="mb-1 text-sm">Keys in index order</legend>
                {keys.map((key, index) => <div key={index} className="flex flex-wrap gap-2">
                  <Input required maxLength={128} placeholder="business_key" aria-label={`Field ${index + 1}`}
                    value={key.field} onChange={(event) => setKeys(keys.map((item, i) =>
                      i === index ? { ...item, field: event.target.value } : item))} />
                  <Select aria-label={`Direction ${index + 1}`} value={key.direction}
                    onChange={(event) => {
                      const direction = event.target.value === "desc" ? "desc" : "asc";
                      setKeys(keys.map((item, i) => i === index ? { ...item, direction } : item));
                    }}>
                    <option value="asc">Ascending</option><option value="desc">Descending</option>
                  </Select>
                  {keys.length > 1 && <Button variant="ghost" type="button" aria-label={`Remove key ${index + 1}`}
                    onClick={() => setKeys(keys.filter((_, i) => i !== index))}>Remove</Button>}
                </div>)}
              </fieldset>
              <div className="flex flex-wrap gap-2">
                {keys.length < 8 && <Button variant="secondary" type="button"
                  onClick={() => setKeys([...keys, { field: "", direction: "asc" }])}>Add key</Button>}
                <Button type="submit" disabled={changeIndex.isPending}>Preview index</Button>
              </div>
            </form>
            {!preview && changeIndex.isError && <ErrorState error={changeIndex.error} />}
          </Card>}

          <Card className="space-y-3">
            <h2 className="font-semibold">Query diagnostics</h2>
            <form className="space-y-3" onSubmit={(event) => { event.preventDefault(); diagnose.mutate("explain"); }}>
              <label className="grid gap-1 text-sm">Structured search options
                <textarea className="rounded border border-[hsl(var(--border))] bg-[hsl(var(--background))] p-3 font-mono text-sm"
                  rows={7} value={query} onChange={(event) => setQuery(event.target.value)} />
              </label>
              <p className="text-xs text-[hsl(var(--muted-foreground))]">Use the same filter, sort, fields, limit and cursor as the search. Set compact to true to reproduce MCP searches without a field projection.</p>
              <label className="flex gap-2 text-sm"><input type="checkbox" checked={executionStats}
                onChange={(event) => setExecutionStats(event.target.checked)} />Run a bounded page and collect execution statistics</label>
              <div className="flex flex-wrap gap-2">
                <Button type="submit" disabled={diagnose.isPending}>Explain query</Button>
                <Button type="button" variant="secondary" disabled={diagnose.isPending}
                  onClick={() => diagnose.mutate("recommend")}>Recommend indexes</Button>
              </div>
            </form>
            {diagnose.isError && <ErrorState error={diagnose.error} />}
            {diagnose.data && <>
              <QueryPlan plan={diagnose.data.plan} />
              {diagnose.data.recommendations && <div className="space-y-2">
                <h3 className="font-semibold">Recommendations</h3>
                {diagnose.data.recommendations.length === 0 && <p className="text-sm">No additional candidate for this query shape.</p>}
                {diagnose.data.recommendations.map((candidate) => (
                  <div key={JSON.stringify(candidate.keys)} className="space-y-1 border-t border-[hsl(var(--border))] pt-2 text-sm">
                    <p className="font-mono">{candidate.keys.map((key) => key.field + " " + key.direction).join(", ")}</p>
                    <p>{candidate.reason}</p>
                    {candidate.status === "covered" && <p>Existing index: {candidate.existing_indexes.join(", ")}</p>}
                    {canManage && candidate.status === "candidate" && <Button size="sm" variant="secondary"
                      disabled={changeIndex.isPending} onClick={() => previewChange({
                        operation: "create", name: "recommended", keys: candidate.keys,
                      })}>Preview recommended index</Button>}
                  </div>
                ))}
                {diagnose.data.notes?.map((note) => <p key={note} className="text-xs">{note}</p>)}
              </div>}
            </>}
          </Card>
        </>}
      </div>
      {preview && <Modal open onClose={() => {
        if (!changeIndex.isPending) { setPreview(null); changeIndex.reset(); }
      }} title={preview.change.operation === "drop" ? "Confirm index removal" : "Confirm index build"}>
        <form className="space-y-3" onSubmit={(event) => {
          event.preventDefault();
          changeIndex.mutate(preview);
        }}>
          <p className="break-all font-mono text-sm">{preview.result.name}</p>
          {preview.result.keys && <p className="text-sm">{keysLabel(preview.result.keys)}</p>}
          {preview.result.partial_filter && <pre className="overflow-auto text-xs">{JSON.stringify(preview.result.partial_filter, null, 2)}</pre>}
          <p className="text-sm">This confirmation expires after {preview.result.expires_in_seconds / 60} minutes.</p>
          {preview.change.operation === "create" && <p className="text-sm">Building an index can use CPU, memory and disk on the database server.</p>}
          {preview.change.operation === "drop" && <label className="grid gap-1 text-sm">Type the full index name to confirm
            <Input required value={confirmName} onChange={(event) => setConfirmName(event.target.value)} autoComplete="off" />
          </label>}
          {changeIndex.isError && <ErrorState error={changeIndex.error} />}
          <Button type="submit" disabled={changeIndex.isPending
            || (preview.change.operation === "drop" && confirmName !== preview.result.name)}>
            {changeIndex.isPending ? "Applying…" : preview.change.operation === "drop" ? "Remove index" : "Build index"}
          </Button>
        </form>
      </Modal>}
    </>
  );
}

function QueryPlan({ plan }: { plan: Plan }) {
  const metrics = [
    ["COLLSCAN", flag(plan.COLLSCAN)], ["IXSCAN", flag(plan.IXSCAN)],
    ["Blocking sort", flag(plan.blocking_sort)], ["Execution time (ms)", num(plan.executionTimeMillis)],
    ["Documents examined", num(plan.totalDocsExamined)], ["Index keys examined", num(plan.totalKeysExamined)],
    ["Rows returned to search", num(plan.nReturned)],
  ];
  return <div className="space-y-2">
    {plan.timed_out && <p role="status" className="text-sm">MongoDB exceeded the {num(plan.max_time_ms)} ms budget.</p>}
    <dl className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
      {metrics.map(([label, value]) => <div key={label}>
        <dt>{label}</dt><dd className="font-semibold">{value}</dd>
      </div>)}
    </dl>
    {plan.stages.length > 0 && <ul aria-label="Winning plan stages" className="max-h-64 overflow-auto font-mono text-xs">
      {plan.stages.map((step, index) => <li key={index} style={{ paddingInlineStart: Math.min(step.depth, 12) * 12 }}>
        {step.stage}{step.indexName ? ` · ${step.indexName}` : ""}
      </li>)}
    </ul>}
  </div>;
}
