import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button, Card, ErrorState, Input, Select } from "@/components/ui/primitives";
import { apiFetch } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";

type BackupPolicy = {
  provider: "local" | "azure_blob" | "google_drive";
  retention_days: number;
  local_path: string;
  azure_container: string;
  azure_prefix: string;
  drive_folder_id: string;
};

const queryKey = ["deployment-backup"];

function BackupForm({ initial }: { initial: BackupPolicy }) {
  const client = useQueryClient();
  const [policy, setPolicy] = useState(initial);
  const [days, setDays] = useState(String(initial.retention_days));
  const save = useMutation({
    mutationFn: () => apiFetch<BackupPolicy>("/deployment/backup", {
      method: "PUT",
      body: { ...policy, retention_days: Number(days) },
    }),
    onSuccess: (updated) => client.setQueryData(queryKey, updated),
  });

  return (
    <form className="mt-4 max-w-lg space-y-4" onSubmit={(event) => {
      event.preventDefault();
      if (!save.isPending) save.mutate();
    }}>
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="grid gap-1 text-sm font-medium">
          Destination
          <Select value={policy.provider} onChange={(event) => {
            setPolicy({ ...policy, provider: event.target.value as BackupPolicy["provider"] });
          }}>
            <option value="local">Local folder</option>
            <option value="azure_blob">Azure Blob Storage</option>
            <option value="google_drive">Google Drive</option>
          </Select>
        </label>
        <label className="grid gap-1 text-sm font-medium">
          Retention (days)
          <Input type="number" value={days} min={1} max={3650} step={1} required
            onChange={(event) => setDays(event.target.value)} />
        </label>
      </div>
      {policy.provider === "local" && (
        <label className="grid gap-1 text-sm font-medium">
          Absolute folder path
          <Input value={policy.local_path} placeholder="Use the scheduled job's default folder"
            onChange={(event) => setPolicy({ ...policy, local_path: event.target.value })} />
        </label>
      )}
      {policy.provider === "azure_blob" && (
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="grid gap-1 text-sm font-medium">
            Blob container
            <Input required value={policy.azure_container}
              onChange={(event) => setPolicy({ ...policy, azure_container: event.target.value })} />
          </label>
          <label className="grid gap-1 text-sm font-medium">
            Blob prefix
            <Input value={policy.azure_prefix}
              onChange={(event) => setPolicy({ ...policy, azure_prefix: event.target.value })} />
          </label>
        </div>
      )}
      {policy.provider === "google_drive" && (
        <label className="grid gap-1 text-sm font-medium">
          Shared Drive folder ID
          <Input required value={policy.drive_folder_id}
            onChange={(event) => setPolicy({ ...policy, drive_folder_id: event.target.value })} />
        </label>
      )}
      {policy.provider !== "local" && (
        <p className="text-sm text-[hsl(var(--muted-foreground))]">
          The scheduled runner uses its configured provider credentials and encryption key.
        </p>
      )}
      <Button type="submit" disabled={save.isPending}>
        {save.isPending ? "Saving…" : "Save backup settings"}
      </Button>
      {save.isSuccess && <p role="status" className="text-sm">Saved. The next backup will use these settings.</p>}
      {save.isError && <ErrorState error={save.error} />}
    </form>
  );
}

export function BackupSettingsCard() {
  const policy = useQuery({
    queryKey,
    queryFn: () => apiFetch<BackupPolicy>("/deployment/backup"),
    retry: false,
  });
  if (policy.error instanceof ApiError && policy.error.status === 403) return null;
  if (!policy.data) return policy.error ? <ErrorState error={policy.error} /> : null;

  return (
    <Card>
      <h2 className="text-base font-semibold">Deployment backups</h2>
      <p className="mt-1 text-sm text-[hsl(var(--muted-foreground))]">
        Set the destination and retention for scheduled backups of this installation.
      </p>
      <BackupForm initial={policy.data} />
    </Card>
  );
}
