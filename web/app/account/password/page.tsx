import { useState, type FormEvent } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { AppShell } from "@/components/layout/AppShell";
import { Button, Card, Input, PageHeader } from "@/components/ui/primitives";
import { useExportDownloads } from "@/components/ExportDownloads";
import { useToast } from "@/components/providers";
import { apiAuthPost, apiFetch } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { useRouter } from "@/lib/router";

export default function ChangePasswordPage() {
  const router = useRouter();
  const client = useQueryClient();
  const { clearExports } = useExportDownloads();
  const { toast } = useToast();
  const [current, setCurrent] = useState("");
  const [password, setPassword] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;
    if (password !== confirmation) {
      setError("The new passwords must match.");
      return;
    }

    setError(null);
    setSubmitting(true);
    try {
      await apiFetch("/me/password", {
        method: "POST", body: { current_password: current, new_password: password },
      });
      await apiAuthPost("/api/auth/logout").catch(() => {});
      clearExports();
      client.clear();
      toast({ title: "Password changed", description: "Sign in with your new password.", variant: "success" });
      router.replace("/login");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not change your password. Try again.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <AppShell>
      <PageHeader title="Change password" />
      <Card className="max-w-md">
        <form className="space-y-4" onSubmit={submit}>
          <div className="space-y-1">
            <label htmlFor="current-password" className="text-sm font-medium">Current password</label>
            <Input id="current-password" type="password" autoComplete="current-password" required
              maxLength={256} value={current} onChange={(event) => setCurrent(event.target.value)} />
          </div>
          <div className="space-y-1">
            <label htmlFor="new-password" className="text-sm font-medium">New password</label>
            <Input id="new-password" type="password" autoComplete="new-password" required
              minLength={12} maxLength={256} value={password} aria-describedby="new-password-help"
              onChange={(event) => setPassword(event.target.value)} />
            <p id="new-password-help" className="text-xs text-[hsl(var(--muted-foreground))]">
              Use at least 12 characters.
            </p>
          </div>
          <div className="space-y-1">
            <label htmlFor="confirm-password" className="text-sm font-medium">Confirm new password</label>
            <Input id="confirm-password" type="password" autoComplete="new-password" required
              minLength={12} maxLength={256} value={confirmation}
              onChange={(event) => setConfirmation(event.target.value)} />
          </div>
          {error && <p role="alert" className="text-sm text-[hsl(var(--destructive))]">{error}</p>}
          <Button type="submit" disabled={submitting}>
            {submitting ? "Updating password…" : "Change password"}
          </Button>
        </form>
      </Card>
    </AppShell>
  );
}
