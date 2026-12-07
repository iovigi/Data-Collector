import { useQuery } from "@tanstack/react-query";
import { useEffect } from "react";
import { useRouter } from "@/lib/router";
import { apiFetch } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { ErrorState } from "@/components/ui/primitives";
import type { Workspace } from "@/lib/api/types";

export default function HomeRedirectPage() {
  const router = useRouter();

  const workspaces = useQuery({
    queryKey: ["workspaces"],
    queryFn: () => apiFetch<{ items: Workspace[] }>("/workspaces"),
  });
  const result = workspaces.data;
  const error = workspaces.error;

  useEffect(() => {
    if (error instanceof ApiError && error.status === 401) {
      router.replace("/login");
    } else if (result) {
      const saved = window.localStorage.getItem("dc-last-workspace");
      const workspace = result.items.find((item) => item.id === saved) ?? result.items[0];
      router.replace(workspace ? `/w/${workspace.id}/overview` : "/onboarding/create-workspace");
    }
  }, [error, result, router]);

  return (
    <div className="flex min-h-screen items-center justify-center bg-[hsl(var(--surface))] text-sm text-[hsl(var(--muted-foreground))]">
      {error && !(error instanceof ApiError && error.status === 401) ? (
        <ErrorState error={error} onRetry={() => workspaces.refetch()} />
      ) : "Loading workspace..."}
    </div>
  );
}
