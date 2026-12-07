import { useEffect, useState, type FormEvent } from "react";
import { KeyRound } from "lucide-react";
import { useLocation } from "react-router";
import { Button, Card, Input } from "@/components/ui/primitives";
import { apiAuthPost } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { Link } from "@/lib/router";

export default function ResetPasswordPage() {
  const { search, hash } = useLocation();
  const [reset] = useState(() => {
    const params = new URLSearchParams(search);
    return {
      account: params.get("account") ?? "",
      request: params.get("request") ?? "",
      proof: new URLSearchParams(hash.slice(1)).get("proof") ?? "",
    };
  });
  const [password, setPassword] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [complete, setComplete] = useState(false);
  const hasLink = /^[a-f0-9]{24}$/.test(reset.account)
    && /^[A-Za-z0-9_-]{16}$/.test(reset.request)
    && /^[A-Za-z0-9_-]{43}$/.test(reset.proof);

  useEffect(() => {
    // The form already holds the credentials. Remove them from the address bar and history.
    if (search || hash) window.history.replaceState(window.history.state, "", "/reset-password");
  }, [search, hash]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;
    if (password !== confirmation) {
      setError("The passwords must match.");
      return;
    }
    setError(null);
    setSubmitting(true);
    try {
      await apiAuthPost("/api/auth/reset-password", { ...reset, password });
      setPassword("");
      setConfirmation("");
      setComplete(true);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not reset your password. Try again.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <main className="flex min-h-screen items-center justify-center bg-[hsl(var(--surface))] p-4">
      <Card className="w-full max-w-md space-y-5 p-6 sm:p-8">
        <header className="space-y-2">
          <KeyRound className="size-6 text-[hsl(var(--primary))]" aria-hidden="true" />
          <h1 className="text-xl font-semibold">Reset your password</h1>
        </header>
        {complete ? (
          <p role="status" className="text-sm">Password updated. Sign in with your new password.</p>
        ) : hasLink ? (
          <form onSubmit={submit} className="space-y-4">
            <div className="space-y-1">
              <label htmlFor="reset-password" className="text-sm font-medium">New password</label>
              <Input id="reset-password" type="password" autoComplete="new-password" required
                minLength={12} maxLength={256} value={password}
                aria-describedby="reset-password-help"
                onChange={(event) => setPassword(event.target.value)} />
              <p id="reset-password-help" className="text-xs text-[hsl(var(--muted-foreground))]">
                Use at least 12 characters.
              </p>
            </div>
            <div className="space-y-1">
              <label htmlFor="reset-confirm" className="text-sm font-medium">Confirm new password</label>
              <Input id="reset-confirm" type="password" autoComplete="new-password" required
                minLength={12} maxLength={256} value={confirmation}
                onChange={(event) => setConfirmation(event.target.value)} />
            </div>
            {error && <p role="alert" className="text-sm text-[hsl(var(--destructive))]">{error}</p>}
            <Button type="submit" className="w-full" disabled={submitting}>
              {submitting ? "Updating password…" : "Reset password"}
            </Button>
          </form>
        ) : (
          <p role="alert" className="text-sm">Open the full password reset link sent by your administrator.</p>
        )}
        <Link href="/login" className="text-sm text-[hsl(var(--primary))] hover:underline">Go to sign in</Link>
      </Card>
    </main>
  );
}
