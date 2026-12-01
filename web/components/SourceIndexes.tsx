import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Badge, Button, ErrorState, Input, Modal, Select } from "@/components/ui/primitives";
import { apiFetch } from "@/lib/api/client";

type IndexKey = { field: string; order: "asc" | "desc" };
type Definition = { name: string; method: string; keys: IndexKey[]; unique: boolean };
type Change = {
  operation: "create" | "replace" | "drop";
  existing_name?: string;
  definition?: Definition;
};
type Catalog = { items: { name: string; definition: string; manageable: boolean }[]; methods: string[] };

const methods: Record<string, string> = {
  btree: "B-tree",
  hash: "Hash",
  gin: "GIN",
  gist: "GiST",
  brin: "BRIN",
  fulltext: "Full-text",
  spatial: "Spatial",
  nonclustered: "Nonclustered",
  columnstore: "Nonclustered columnstore",
  hashed: "Hashed",
  text: "Text",
  "2dsphere": "2dsphere",
};

export function SourceIndexes({ path, name, kind, manager, onClose }: {
  path: string; name: string; kind: string; manager: boolean; onClose: () => void;
}) {
  const client = useQueryClient();
  const queryKey = ["source-indexes", path];
  const catalog = useQuery({ queryKey, queryFn: () => apiFetch<Catalog>(path) });
  const [draft, setDraft] = useState<Change | null>(null);
  const [preview, setPreview] = useState<{ change: Change; steps: string[] } | null>(null);
  const [notice, setNotice] = useState("");
  const mutate = useMutation({
    mutationFn: ({ change, apply }: { change: Change; apply: boolean }) =>
      apiFetch<{ steps: string[]; applied: boolean }>(path, { method: "POST", body: { ...change, apply } }),
    onSuccess: (result, { change, apply }) => {
      if (apply) {
        setDraft(null);
        setPreview(null);
        setNotice("Index change applied.");
      } else {
        setPreview({ change, steps: result.steps });
      }
    },
    onSettled: (_result, _error, { apply }) => {
      if (apply) void client.invalidateQueries({ queryKey });
    },
  });
  const available = catalog.data?.methods ?? [];
  const canChange = manager && available.length > 0;
  const definition = draft?.definition;
  const sortable = definition?.method === "btree" || definition?.method === "nonclustered";
  const singleKey = ["hash", "hashed", "spatial", "2dsphere"].includes(definition?.method ?? "");

  function start(operation: Change["operation"], existingName?: string) {
    mutate.reset();
    setNotice("");
    setPreview(null);
    setDraft({
      operation,
      existing_name: existingName,
      definition: operation === "drop" ? undefined : {
        name: kind === "mongodb" ? "" : existingName ?? "",
        method: available[0] ?? "btree",
        keys: [{ field: "", order: "asc" }],
        unique: false,
      },
    });
  }

  function updateDefinition(changes: Partial<Definition>) {
    if (draft && definition) setDraft({ ...draft, definition: { ...definition, ...changes } });
  }

  return (
    <Modal open onClose={mutate.isPending ? () => {} : onClose} title={"Indexes for " + name}>
      <div className="space-y-4">
        {catalog.isLoading && <p className="text-sm">Loading indexes…</p>}
        {catalog.isError && <ErrorState error={catalog.error} onRetry={() => catalog.refetch()} />}
        {notice && <p role="status" className="text-sm text-[hsl(var(--success))]">{notice}</p>}
        {catalog.data && (
          <>
            {canChange && <Button size="sm" disabled={mutate.isPending} onClick={() => start("create")}>Create index</Button>}
            {catalog.data.items.length === 0 && <p className="text-sm">No indexes on this source.</p>}
            {catalog.data.items.length > 0 && (
              <ul className="max-h-64 divide-y divide-[hsl(var(--border))] overflow-auto">
                {catalog.data.items.map((index) => (
                  <li className="flex flex-wrap justify-between gap-2 py-2" key={index.name}>
                    <div className="min-w-0 flex-1">
                      <p className="break-all font-medium">{index.name}</p>
                      <p className="break-words text-xs text-[hsl(var(--muted-foreground))]">{index.definition}</p>
                    </div>
                    {!index.manageable && <Badge>Protected</Badge>}
                    {canChange && index.manageable && (
                      <div className="flex items-start gap-1">
                        <Button size="sm" variant="secondary" disabled={mutate.isPending}
                          onClick={() => start("replace", index.name)}>Replace</Button>
                        <Button size="sm" variant="ghost" disabled={mutate.isPending}
                          onClick={() => start("drop", index.name)}>Remove</Button>
                      </div>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </>
        )}

        {draft && (
          <form className="space-y-3 border-t border-[hsl(var(--border))] pt-4"
            onSubmit={(event) => {
              event.preventDefault();
              if (!preview) mutate.mutate({ change: draft, apply: false });
            }}>
            <h3 className="break-all font-semibold">
              {draft.operation === "create" ? "Create index" :
                (draft.operation === "replace" ? "Replace " : "Remove ") + draft.existing_name}
            </h3>
            {kind === "mongodb" && draft.operation === "replace" && (
              <p className="text-sm">Use a new name. MongoDB builds the replacement before removing the original.</p>
            )}
            {definition && !preview && (
              <>
                <label className="grid gap-1 text-sm">Index name
                  <Input required maxLength={63} value={definition.name}
                    onChange={(event) => updateDefinition({ name: event.target.value })} />
                </label>
                <label className="grid gap-1 text-sm">Index method
                  <Select value={definition.method} onChange={(event) => {
                    const method = event.target.value;
                    const keys = ["hash", "hashed", "spatial", "2dsphere"].includes(method)
                      ? definition.keys.slice(0, 1) : definition.keys;
                    updateDefinition({ method, unique: false, keys: keys.map((key) => ({ ...key, order: "asc" })) });
                  }}>
                    {available.map((method) => <option key={method} value={method}>{methods[method] ?? method}</option>)}
                  </Select>
                </label>
                <fieldset className="space-y-2">
                  <legend className="mb-1 text-sm font-medium">Index keys in order</legend>
                  {definition.keys.map((item, index) => (
                    <div className="flex flex-wrap gap-2 sm:flex-nowrap" key={index}>
                      <Input className="min-w-0 flex-1" required maxLength={128}
                        aria-label={(kind === "mongodb" ? "Field " : "Column ") + (index + 1)}
                        value={item.field}
                        onChange={(event) => updateDefinition({ keys: definition.keys.map((key, position) =>
                          position === index ? { ...key, field: event.target.value } : key) })} />
                      {sortable && <Select aria-label={"Order " + (index + 1)} value={item.order}
                        onChange={(event) => {
                          const order = event.target.value === "desc" ? "desc" : "asc";
                          updateDefinition({ keys: definition.keys.map((key, position) =>
                            position === index ? { ...key, order } : key) });
                        }}>
                        <option value="asc">Ascending</option>
                        <option value="desc">Descending</option>
                      </Select>}
                      {definition.keys.length > 1 && <Button variant="ghost" type="button" size="sm"
                        aria-label={"Remove key " + (index + 1)}
                        onClick={() => updateDefinition({ keys: definition.keys.filter((_, position) => position !== index) })}>
                        Remove
                      </Button>}
                    </div>
                  ))}
                </fieldset>
                {!singleKey && definition.keys.length < 16 &&
                  <Button variant="secondary" type="button" size="sm"
                    onClick={() => updateDefinition({ keys: [...definition.keys, { field: "", order: "asc" }] })}>
                    Add key
                  </Button>}
                {sortable && <label className="flex gap-2 text-sm"><input type="checkbox" checked={definition.unique}
                  onChange={(event) => updateDefinition({ unique: event.target.checked })} />Unique index</label>}
              </>
            )}
            {preview && <pre className="whitespace-pre-wrap break-words rounded border border-[hsl(var(--border))] p-3 text-xs">
              {preview.steps.join("\n")}
            </pre>}
            {mutate.isError && <ErrorState error={mutate.error} />}
            <div className="flex flex-wrap gap-2">
              <Button variant="ghost" type="button" disabled={mutate.isPending}
                onClick={() => { setDraft(null); setPreview(null); mutate.reset(); }}>Cancel</Button>
              {!preview && <Button type="submit" disabled={mutate.isPending}>Preview</Button>}
              {preview && <Button type="button" disabled={mutate.isPending}
                onClick={() => mutate.mutate({ change: preview.change, apply: true })}>
                {draft.operation === "drop" ? "Confirm removal" : "Apply index change"}
              </Button>}
            </div>
          </form>
        )}
      </div>
    </Modal>
  );
}
