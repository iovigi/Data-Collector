import React, { useState } from "react";
import { Database, File, Settings2 } from "lucide-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AppShell } from "@/components/layout/AppShell";
import { Badge, Button, Card, CopyButton, EmptyState, ErrorState, Modal, PageHeader, Select, SkeletonTable } from "@/components/ui/primitives";
import { JsonTree } from "@/components/data/JsonTree";
import { NestedValuePreview } from "@/components/data/NestedValuePreview";
import { apiFetch } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import type { DataSource, DataSourceRows, WorkspaceCapabilities } from "@/lib/api/types";

const storedMongo: DataSource = { id: null, name: "Stored MongoDB records", kind: "builtin_mongodb" };
const sourceTypes: Record<DataSource["kind"], string> = {
  builtin_mongodb: "MongoDB storage",
  local_file: "Local file",
  azure_blob: "Azure Blob Storage",
  google_drive: "Google Drive",
  postgresql: "PostgreSQL",
  mysql: "MySQL",
  sqlserver: "SQL Server",
  mongodb: "External MongoDB",
  custom: "Custom adapter",
  unavailable: "Unavailable",
};

export function CollectionSourceExplorer({
  workspaceId,
  collectionId,
  renderStoredRecords,
}: {
  workspaceId: string;
  collectionId: string;
  renderStoredRecords: (sourceControl: React.ReactNode) => React.ReactNode;
}) {
  const queryClient = useQueryClient();
  const selectionKey = ["collection-source", workspaceId, collectionId];
  const rowsKey = ["collection-source-rows", workspaceId, collectionId];
  const [showStored, setShowStored] = useState(false);
  const [showPicker, setShowPicker] = useState(false);
  const selection = useQuery({
    queryKey: selectionKey,
    queryFn: ({ signal }) => apiFetch<DataSource>(`/collections/${collectionId}/source`, { signal }),
  });
  const capabilities = useQuery({
    queryKey: ["capabilities", workspaceId],
    queryFn: () => apiFetch<WorkspaceCapabilities>(`/workspaces/${workspaceId}/capabilities`),
  });

  const selected = selection.data && typeof selection.data.kind === "string" ? selection.data : storedMongo;
  const active = showStored ? storedMongo : selected;
  const canManage = capabilities.data?.features?.can_manage_collections === true;

  if (selection.isPending) {
    return <AppShell workspaceId={workspaceId}><SkeletonTable rows={5} /></AppShell>;
  }
  const sourceControl = (
    <>
      <Card className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-3">
          {active.kind === "local_file" || active.kind === "azure_blob" || active.kind === "google_drive"
            ? <File className="h-4 w-4 shrink-0" aria-hidden="true" />
            : <Database className="h-4 w-4 shrink-0" aria-hidden="true" />}
          <div className="min-w-0">
            <div className="text-xs text-[hsl(var(--muted-foreground))]">Data source</div>
            <div className="break-words text-sm font-medium">{active.name}</div>
          </div>
          {active.id && <Badge>Read-only</Badge>}
        </div>
        <div className="flex flex-wrap gap-2">
          {selected.id && (
            <Button size="sm" variant="secondary" onClick={() => setShowStored(!showStored)}>
              {showStored ? "View selected source" : "View stored MongoDB records"}
            </Button>
          )}
          {canManage && (
            <Button size="sm" variant="secondary" onClick={() => setShowPicker(true)}>
              <Settings2 className="h-3.5 w-3.5" aria-hidden="true" />
              Change source
            </Button>
          )}
        </div>
        {selection.isError && (
          <div className="flex w-full flex-wrap items-center gap-2 text-sm" role="status">
            The source selection is unavailable.
            <Button size="sm" variant="ghost" onClick={() => selection.refetch()}>Retry</Button>
          </div>
        )}
      </Card>
      {showPicker && (
        <SourcePicker
          key={selected.id ?? "stored"}
          workspaceId={workspaceId}
          collectionId={collectionId}
          selectedId={selected.id}
          onClose={() => setShowPicker(false)}
          onSelect={(source) => {
            queryClient.removeQueries({ queryKey: rowsKey });
            queryClient.setQueryData(selectionKey, source);
            setShowStored(false);
            setShowPicker(false);
          }}
        />
      )}
    </>
  );
  if (!active.id) return renderStoredRecords(sourceControl);
  return (
    <AppShell workspaceId={workspaceId}>
      <PageHeader title="Data Explorer" />
      {sourceControl}
      <ExternalSourceRows
        key={active.id}
        source={active}
        queryKey={rowsKey}
        collectionId={collectionId}
        onReloadSelection={() => selection.refetch()}
      />
    </AppShell>
  );
}

function SourcePicker({
  workspaceId,
  collectionId,
  selectedId,
  onClose,
  onSelect,
}: {
  workspaceId: string;
  collectionId: string;
  selectedId: string | null;
  onClose: () => void;
  onSelect: (source: DataSource) => void;
}) {
  const [draft, setDraft] = useState(selectedId ?? "");
  const sources = useQuery({
    queryKey: ["collection-source-options", workspaceId, collectionId],
    queryFn: ({ signal }) =>
      apiFetch<{ items: DataSource[] }>(`/collections/${collectionId}/sources`, { signal }),
  });
  const select = useMutation({
    mutationFn: () => apiFetch<DataSource>(`/collections/${collectionId}/source`, {
      method: "PUT",
      body: { source_id: draft || null },
    }),
    onSuccess: onSelect,
  });

  return (
    <Modal open onClose={() => { if (!select.isPending) onClose(); }} title="Change data source">
      <form
        className="space-y-4"
        onSubmit={(event) => {
          event.preventDefault();
          select.mutate();
        }}
      >
        <p className="text-sm text-[hsl(var(--muted-foreground))]">
          Choose which source opens by default for this collection. Use Stored MongoDB records to open the existing records.
        </p>
        {sources.isError && <ErrorState error={sources.error} onRetry={() => sources.refetch()} />}
        {select.isError && <ErrorState error={select.error} />}
        {sources.data && (
          <>
            <Select
              aria-label="Collection data source"
              className="w-full"
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
            >
              {selectedId && !sources.data.items.some((item) => item.id === selectedId) && (
                <option value={selectedId} disabled>Unavailable source</option>
              )}
              {sources.data.items.map((item) => (
                <option key={item.id ?? "stored"} value={item.id ?? ""}>
                  {item.name}{item.id ? ` · ${sourceTypes[item.kind]}` : ""}
                </option>
              ))}
            </Select>
            {sources.data.items.length === 1 && (
              <p className="text-sm text-[hsl(var(--muted-foreground))]">
                This workspace has no configured external sources.
              </p>
            )}
          </>
        )}
        <div className="flex justify-end gap-2">
          <Button type="button" variant="secondary" disabled={select.isPending} onClick={onClose}>Cancel</Button>
          <Button type="submit" disabled={select.isPending || !sources.data || draft === (selectedId ?? "")}>
            {select.isPending ? "Saving…" : "Use source"}
          </Button>
        </div>
      </form>
    </Modal>
  );
}

function ExternalSourceRows({
  source,
  queryKey,
  collectionId,
  onReloadSelection,
}: {
  source: DataSource;
  queryKey: string[];
  collectionId: string;
  onReloadSelection: () => void;
}) {
  const queryClient = useQueryClient();
  const [limit, setLimit] = useState(25);
  const [pages, setPages] = useState<Array<string | null>>([null]);
  const [inspected, setInspected] = useState<Record<string, unknown> | null>(null);
  const cursor = pages.at(-1);
  const rows = useQuery({
    queryKey: [...queryKey, source.id, limit, cursor],
    queryFn: ({ signal }) => {
      const params = new URLSearchParams({ limit: String(limit), source_id: source.id ?? "" });
      if (cursor) params.set("cursor", cursor);
      return apiFetch<DataSourceRows>(`/collections/${collectionId}/source/rows?${params}`, { signal });
    },
    enabled: source.kind !== "unavailable",
    retry: false,
  });
  const items = rows.data?.items ?? [];
  const columns = [...new Set(items.flatMap((row) => Object.keys(row)))].slice(0, 6);

  if (source.kind === "unavailable") {
    return <EmptyState title="Source unavailable" description="Choose another source or open the stored MongoDB records." />;
  }

  return (
    <>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-medium">{sourceTypes[source.kind]}</h2>
        <Select
          aria-label="Source page size"
          value={limit}
          onChange={(event) => {
            setLimit(Number(event.target.value));
            setPages([null]);
          }}
        >
          {[1, 10, 25, 50].map((size) => <option key={size} value={size}>{size} per page</option>)}
        </Select>
      </div>
      {rows.isPending && <SkeletonTable rows={5} />}
      {rows.isError && (
        <ErrorState error={rows.error} onRetry={() => {
          if (rows.error instanceof ApiError && rows.error.status === 409) {
            onReloadSelection();
            void queryClient.invalidateQueries({ queryKey });
            setPages([null]);
          } else {
            void rows.refetch();
          }
        }} />
      )}
      {rows.isSuccess && !items.length && (
        <EmptyState title="No source rows" description="The source returned no rows for this page." />
      )}
      {items.length > 0 && (
        <div className="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
          <table className="w-full text-left text-sm">
            <thead className="bg-[hsl(var(--surface))]">
              <tr>
                <th scope="col" className="p-3">Record</th>
                {columns.map((key) => <th key={key} scope="col" className="p-3">{key}</th>)}
              </tr>
            </thead>
            <tbody>
              {items.map((row, index) => (
                <tr key={index} className="border-t border-[hsl(var(--border))]">
                  <td className="p-2">
                    <Button size="sm" variant="secondary" onClick={() => setInspected(row)}>View</Button>
                  </td>
                  {columns.map((key) => (
                    <td key={key} className="max-w-xs p-3">
                      <NestedValuePreview value={Object.hasOwn(row, key) ? row[key] : undefined} />
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {(pages.length > 1 || rows.data?.next_cursor) && (
        <div className="mt-4 flex flex-wrap items-center justify-between gap-2">
          <span className="text-sm text-[hsl(var(--muted-foreground))]">Page {pages.length}</span>
          <div className="flex gap-2">
            {pages.length > 1 && (
              <Button size="sm" variant="ghost" onClick={() => {
                void queryClient.invalidateQueries({
                  queryKey: [...queryKey, source.id, limit, null],
                  exact: true,
                });
                setPages([null]);
              }}>
                First page
              </Button>
            )}
            <Button size="sm" variant="secondary" disabled={pages.length <= 1} onClick={() => setPages(pages.slice(0, -1))}>
              Previous
            </Button>
            <Button size="sm" variant="secondary" disabled={!rows.data?.next_cursor || rows.isFetching} onClick={() => {
              if (rows.data?.next_cursor) setPages([...pages, rows.data.next_cursor]);
            }}>
              Next
            </Button>
          </div>
        </div>
      )}
      <Modal open={inspected !== null} onClose={() => setInspected(null)} title="Source record">
        {inspected && (
          <>
            <CopyButton text={JSON.stringify(inspected, null, 2)} label="Copy JSON" />
            <div className="mt-3 max-h-[60vh] overflow-auto">
              <JsonTree data={inspected} />
            </div>
          </>
        )}
      </Modal>
    </>
  );
}
