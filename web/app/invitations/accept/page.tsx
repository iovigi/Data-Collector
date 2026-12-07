import { useState, type FormEvent } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { MailPlus } from "lucide-react";
import { useLocation } from "react-router";
import { Button, Card, Input } from "@/components/ui/primitives";
import { apiAuthPost } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { Link, useRouter } from "@/lib/router";

export default function AcceptInvitationPage() {
  const { hash } = useLocation();
  const router = useRouter();
  const queryClient = useQueryClient();
  const [email, setEmail] = useState("");
  const [code, setCode] = useState(() => new URLSearchParams(hash.slice(1)).get("code") ?? "");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function accept(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;
    const match = /^([a-f0-9]{24})\.([A-Za-z0-9_-]{1,128})$/.exec(code.trim());
    if (!match) {
      setError("Enter the invitation code, or open the link sent by your administrator.");
      return;
    }

    setError(null);
    setSubmitting(true);
    try {
      const result = await apiAuthPost<{ workspace_id: string }>("/api/auth/invitation", {
        email: email.trim(),
        invitation_id: match[1],
        token: match[2],
        password,
      });
      queryClient.clear();
      router.replace(`/w/${result.workspace_id}/overview`);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not accept your invitation. Try again.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <main className="flex min-h-screen items-center justify-center bg-[hsl(var(--surface))] p-4">
      <Card className="w-full max-w-md space-y-5 p-6 sm:p-8">
        <header className="space-y-2">
          <MailPlus className="size-6 text-[hsl(var(--primary))]" aria-hidden="true" />
          <h1 className="text-xl font-semibold">Accept workspace invitation</h1>
          <p className="text-sm text-[hsl(var(--muted-foreground))]">Use the email address that received this invitation.</p>
        </header>
        <form className="space-y-4" onSubmit={accept}>
          <div className="space-y-1">
            <label htmlFor="invite-email" className="text-sm font-medium">Email address</label>
            <Input id="invite-email" type="email" autoComplete="email" maxLength={254}
              required value={email} onChange={(event) => setEmail(event.target.value)} />
          </div>
          <div className="space-y-1">
            <label htmlFor="invite-code" className="text-sm font-medium">Invitation code</label>
            <Input id="invite-code" type="password" autoComplete="off" maxLength={153}
              required value={code} onChange={(event) => setCode(event.target.value)} />
          </div>
          <div className="space-y-1">
            <label htmlFor="invite-password" className="text-sm font-medium">Password</label>
            <Input id="invite-password" type="password" autoComplete="new-password" maxLength={256}
              aria-describedby="invite-password-help" required value={password}
              onChange={(event) => setPassword(event.target.value)} />
            <p id="invite-password-help" className="text-xs text-[hsl(var(--muted-foreground))]">
              For a new account, choose at least 12 characters. If you already have an account, enter your current password.
            </p>
          </div>
          {error && <p role="alert" className="text-sm text-[hsl(var(--destructive))]">{error}</p>}
          <Button type="submit" className="w-full" disabled={submitting}>
            {submitting ? "Accepting invitation…" : "Accept invitation"}
          </Button>
        </form>
        <Link href="/login" className="text-sm text-[hsl(var(--primary))] hover:underline">Go to sign in</Link>
      </Card>
    </main>
  );
}
