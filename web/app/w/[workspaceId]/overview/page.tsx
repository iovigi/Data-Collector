import { useQuery } from "@tanstack/react-query";
import { ClockAlert, Database, FolderKanban, Layers, ListChecks, RefreshCw, ShieldCheck, XCircle } from "lucide-react";
import { Link, useParams } from "@/lib/router";
import { apiFetch } from "@/lib/api/client";
import type { DashboardActivity, DashboardRecords, DashboardTraffic, WorkspaceCapabilities } from "@/lib/api/types";
import { AppShell } from "@/components/layout/AppShell";
import { WorkspaceJobCharts } from "@/components/WorkspaceJobCharts";
import { WorkspaceTrafficCharts } from "@/components/WorkspaceTrafficCharts";
import { Badge, Button, Card } from "@/components/ui/primitives";

const timeFormat = new Intl.DateTimeFormat(undefined, { timeStyle: "medium" });

function snapshotStatus(
  data: DashboardActivity | DashboardRecords | undefined,
  isFetching: boolean,
  isError: boolean,
  unavailable: string,
) {
  if (data?.as_of) {
    const time = timeFormat.format(new Date(data.as_of));
    return data.status === "stale" || isError ? `Last available · ${time}` : `Updated ${time}`;
  }
  if (isError || data?.status === "unavailable") return unavailable;
  if (isFetching || data?.status === "pending") return "Waiting for data…";
  return unavailable;
}

function ChartPlaceholder({ message, loading }: { message: string; loading: boolean }) {
  return (
    <Card>
      <p className="text-sm text-[hsl(var(--muted-foreground))]" role="status">{message}</p>
      {loading && (
        <div aria-hidden="true" className="mt-5 grid h-36 grid-rows-4 animate-pulse">
          {[0, 1, 2, 3].map((line) => <div key={line} className="border-b border-[hsl(var(--border))]" />)}
        </div>
      )}
    </Card>
  );
}

export default function WorkspaceOverviewPage() {
  const { workspaceId: wid } = useParams<{ workspaceId: string }>();
  const root = `/workspaces/${wid}/dashboard`;
  const activityQuery = useQuery({
    queryKey: ["dashboard-activity", wid],
    queryFn: ({ signal }) => apiFetch<DashboardActivity>(`${root}/activity`, { signal }),
    staleTime: 30_000,
    refetchInterval: (query) => query.state.data?.status === "pending" ? 5_000 : 60_000,
    retry: false,
  });
  const recordsQuery = useQuery({
    queryKey: ["dashboard-records", wid],
    queryFn: ({ signal }) => apiFetch<DashboardRecords>(`${root}/records`, { signal }),
    staleTime: 60_000,
    refetchInterval: (query) => {
      if (query.state.data?.status === "pending") return 5_000;
      if (query.state.error || query.state.data?.status !== "ready") return 15_000;
      return 300_000;
    },
    retry: false,
  });
  const trafficQuery = useQuery({
    queryKey: ["dashboard-traffic", wid],
    queryFn: ({ signal }) => apiFetch<DashboardTraffic>(`${root}/traffic`, { signal }),
    staleTime: 8_000,
    refetchInterval: 10_000,
    retry: false,
  });
  const capsQuery = useQuery({
    queryKey: ["capabilities", wid],
    queryFn: () => apiFetch<WorkspaceCapabilities>(`/workspaces/${wid}/capabilities`),
  });

  const activity = activityQuery.data;
  const counts = activity?.counts;
  const caps = capsQuery.data?.features;
  const traffic = trafficQuery.data;
  const refreshing = activityQuery.isFetching || recordsQuery.isFetching || trafficQuery.isFetching;
  const activityStatus = snapshotStatus(
    activity, activityQuery.isFetching, activityQuery.isError, "Workspace statistics unavailable",
  );
  const recordsStatus = snapshotStatus(
    recordsQuery.data, recordsQuery.isFetching, recordsQuery.isError, "Record count unavailable",
  );
  const stats = [
    { label: "Active records", value: recordsQuery.data?.records_active, icon: Database, hint: recordsStatus },
    { label: "Projects", value: counts?.projects, icon: FolderKanban },
    { label: "Collections", value: counts?.collections, icon: Layers },
    { label: "Completed jobs", value: counts?.jobs_completed, icon: ListChecks },
    { label: "Failed jobs", value: counts?.jobs_failed, icon: XCircle },
    { label: "Stuck jobs", value: counts?.jobs_stuck ?? (counts?.jobs_stuck === null ? "Restricted" : undefined),
      icon: ClockAlert, hint: counts?.jobs_stuck != null ? "Running past the 30-minute worker timeout" : undefined },
    { label: "Audit events", value: counts ? counts.audit_events ?? "Restricted" : undefined, icon: ShieldCheck },
  ];

  function refresh() {
    void activityQuery.refetch({ cancelRefetch: false });
    void recordsQuery.refetch({ cancelRefetch: false });
    void trafficQuery.refetch({ cancelRefetch: false });
  }

  return (
    <AppShell workspaceId={wid}>
      <div className="space-y-6">
        <header className="flex flex-col justify-between gap-5 rounded-xl border border-[hsl(var(--border))] bg-linear-to-br from-[hsl(var(--primary)/0.12)] via-[hsl(var(--surface-elevated))] to-[hsl(var(--surface-elevated))] p-5 sm:p-6 lg:flex-row lg:items-center">
          <div>
            <h1 className="text-2xl font-semibold tracking-tight sm:text-3xl">Workspace Overview</h1>
            <p className="mt-1 text-sm text-[hsl(var(--muted-foreground))]">Data inventory, API traffic and background jobs</p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {caps?.can_manage_collections && (
              <Link href={`/w/${wid}/projects`} className="rounded-md bg-[hsl(var(--primary))] px-3 py-2 text-xs font-medium text-[hsl(var(--primary-foreground))] hover:opacity-90">
                New Project
              </Link>
            )}
            {caps?.can_create_keys && (
              <Link href={`/w/${wid}/keys`} className="rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--surface-elevated))] px-3 py-2 text-xs font-medium hover:bg-[hsl(var(--muted))]">
                Manage API Keys
              </Link>
            )}
            <Button size="sm" variant="secondary" onClick={refresh} disabled={refreshing}>
              <RefreshCw aria-hidden="true" size={14} className={refreshing ? "animate-spin" : ""} />
              {refreshing ? "Refreshing…" : "Refresh"}
            </Button>
          </div>
        </header>

        <section aria-labelledby="inventory-heading">
          <div className="mb-3 flex flex-wrap items-baseline justify-between gap-2">
            <h2 id="inventory-heading" className="text-lg font-semibold">Workspace inventory</h2>
            <p className="text-xs text-[hsl(var(--muted-foreground))]">{activityStatus}</p>
          </div>
          <div className="grid grid-cols-2 gap-3 md:grid-cols-3 2xl:grid-cols-7">
            {stats.map(({ label, value, icon: Icon, hint }) => (
              <Card key={label} className="min-w-0 p-4">
                <div className="flex items-center gap-2 text-sm text-[hsl(var(--muted-foreground))]">
                  <Icon aria-hidden="true" size={16} className="shrink-0 text-[hsl(var(--primary))]" />
                  {label}
                </div>
                <p className="mt-2 break-words text-xl font-semibold tabular-nums sm:text-2xl">
                  {value?.toLocaleString() ?? "—"}
                </p>
                {hint && <p className="mt-1 text-xs text-[hsl(var(--muted-foreground))]">{hint}</p>}
              </Card>
            ))}
          </div>
        </section>

        <section aria-labelledby="traffic-heading">
          <div className="mb-3 flex flex-wrap items-baseline justify-between gap-2">
            <h2 id="traffic-heading" className="text-lg font-semibold">API traffic</h2>
            <p className="text-xs text-[hsl(var(--muted-foreground))]">
              {trafficQuery.isError && traffic
                ? `Last available · ${timeFormat.format(new Date(traffic.as_of))}`
                : "Refreshes every 10 seconds"}
            </p>
          </div>
          {traffic ? <WorkspaceTrafficCharts traffic={traffic} /> : (
            <ChartPlaceholder
              loading={trafficQuery.isPending}
              message={trafficQuery.isError ? "API traffic is temporarily unavailable." : "Loading traffic measurements…"}
            />
          )}
        </section>

        {activity?.job_activity !== null && (
          <section aria-labelledby="jobs-heading">
            <h2 id="jobs-heading" className="mb-3 text-lg font-semibold">Background jobs</h2>
            {activity?.job_activity ? <WorkspaceJobCharts key={wid} activity={activity.job_activity} /> : (
              <ChartPlaceholder loading={activityQuery.isPending || activity?.status === "pending"} message={activityStatus} />
            )}
          </section>
        )}

        <div className="grid gap-4 lg:grid-cols-2">
          <Card>
            <div className="mb-3 flex items-center justify-between gap-2">
              <h2 className="text-base font-semibold">Recent Projects</h2>
              <Link href={`/w/${wid}/projects`} className="text-xs text-[hsl(var(--primary))] hover:underline">View all projects</Link>
            </div>
            {activity?.recent_projects?.length ? (
              <ul className="divide-y divide-[hsl(var(--border))]">
                {activity.recent_projects.map((project) => (
                  <li key={project.id} className="flex items-center justify-between gap-2 py-2.5 text-sm">
                    <Link href={`/w/${wid}/projects/${project.id}`} className="min-w-0 truncate font-medium hover:underline">{project.name}</Link>
                    <Badge tone={project.status === "active" ? "success" : "warning"}>{project.status}</Badge>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="text-sm text-[hsl(var(--muted-foreground))]">{activity?.recent_projects ? "No projects yet." : activityStatus}</p>
            )}
          </Card>

          {activity?.job_activity !== null && (
            <Card>
              <div className="mb-3 flex items-center justify-between gap-2">
                <h2 className="text-base font-semibold">Recent Jobs</h2>
                <Link href={`/w/${wid}/jobs`} className="text-xs text-[hsl(var(--primary))] hover:underline">View all jobs</Link>
              </div>
              {activity?.recent_jobs?.length ? (
                <ul className="divide-y divide-[hsl(var(--border))]">
                  {activity.recent_jobs.map((job) => (
                    <li key={job.id} className="flex items-center justify-between gap-2 py-2.5 text-sm">
                      <span className="font-mono text-xs">{job.type.toUpperCase()} · {job.id.slice(-8)}</span>
                      <Badge tone={job.state === "completed" ? "success" : job.state === "failed" ? "danger" : "primary"}>{job.state}</Badge>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="text-sm text-[hsl(var(--muted-foreground))]">{activity?.recent_jobs ? "No background jobs recorded." : activityStatus}</p>
              )}
            </Card>
          )}
        </div>
      </div>
    </AppShell>
  );
}
