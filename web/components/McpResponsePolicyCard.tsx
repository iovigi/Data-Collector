import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiFetch } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { Button, Card, ErrorState, Input, Select } from "@/components/ui/primitives";

type ResponsePolicy = {
  override: number | null;
  environment_default: number;
  max_output_bytes: number;
  safety_bytes: number;
};

type Mode = "environment" | "limited" | "uncapped";
const key = ["deployment-mcp-policy"];

function PolicyForm({ policy }: { policy: ResponsePolicy }) {
  const client = useQueryClient();
  const [mode, setMode] = useState<Mode>(
    policy.override === null ? "environment" : policy.override === 0 ? "uncapped" : "limited",
  );
  const [limit, setLimit] = useState(String(
    policy.override || policy.environment_default || Math.min(1_048_576, policy.safety_bytes),
  ));
  const [confirmed, setConfirmed] = useState(false);
  const bytes = Number(limit);
  const canSave = mode === "environment" || (mode === "uncapped" ? confirmed :
    Number.isSafeInteger(bytes) && bytes >= 4096 && bytes <= policy.safety_bytes);
  const save = useMutation({
    mutationFn: () => apiFetch<ResponsePolicy>("/deployment/mcp", {
      method: "PUT",
      body: { max_output_bytes: mode === "environment" ? null : mode === "uncapped" ? 0 : bytes },
    }),
    onSuccess: (updated) => client.setQueryData(key, updated),
  });

  return (
    <form className="space-y-3" onSubmit={(event) => {
      event.preventDefault();
      if (canSave) save.mutate();
    }}>
      <div className="flex flex-wrap items-end gap-3">
        <label className="grid gap-1 text-sm">
          JSON response budget
          <Select value={mode} onChange={(event) => {
            setMode(event.target.value as Mode);
            setConfirmed(false);
          }}>
            <option value="environment">Use environment setting</option>
            <option value="limited">Set a byte limit</option>
            <option value="uncapped">Use only server safety budget</option>
          </Select>
        </label>
        {mode === "limited" && (
          <label className="grid gap-1 text-sm">
            Maximum bytes
            <Input type="number" min={4096} max={policy.safety_bytes} step={1} required
              value={limit} onChange={(event) => setLimit(event.target.value)} />
          </label>
        )}
        <Button type="submit" disabled={!canSave || save.isPending} size="sm">
          {save.isPending ? "Saving…" : "Save policy"}
        </Button>
      </div>
      {mode === "uncapped" && (
        <label className="flex items-start gap-2 text-sm">
          <input type="checkbox" className="mt-1" checked={confirmed}
            onChange={(event) => setConfirmed(event.target.checked)} />
          Allow responses up to the server safety budget. Client limits may still apply.
        </label>
      )}
      <p className="text-sm text-[hsl(var(--muted-foreground))]">
        Active budget {Math.min(policy.max_output_bytes || policy.safety_bytes, policy.safety_bytes).toLocaleString()} bytes.
        {" "}File downloads use a separate streaming budget.
      </p>
      {save.isSuccess && <p role="status" className="text-sm">Policy saved.</p>}
      {save.isError && <ErrorState error={save.error} />}
    </form>
  );
}

export function McpResponsePolicyCard() {
  const policy = useQuery({
    queryKey: key,
    queryFn: () => apiFetch<ResponsePolicy>("/deployment/mcp"),
    retry: false,
  });
  if (policy.error instanceof ApiError && policy.error.status === 403) return null;
  if (!policy.data) return null;

  return (
    <Card className="space-y-3">
      <h2 className="text-base font-semibold">Deployment MCP response policy</h2>
      <PolicyForm policy={policy.data} />
    </Card>
  );
}
