import { useState } from "react";
import { Card, Select } from "@/components/ui/primitives";
import type { DashboardJobDay } from "@/lib/api/types";

const STATES = [
  { id: "completed", label: "Completed", color: "bg-[hsl(var(--success))]" },
  { id: "failed", label: "Failed", color: "bg-[hsl(var(--destructive))]" },
  { id: "running", label: "Running", color: "bg-[hsl(var(--primary))]" },
  { id: "queued", label: "Queued", color: "bg-[hsl(var(--warning))]" },
  { id: "cancelled", label: "Cancelled", color: "bg-[hsl(var(--muted-foreground))]" },
] as const;

const dateFormat = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  timeZone: "UTC",
});
const compactNumber = new Intl.NumberFormat(undefined, { notation: "compact" });

function formatDate(date: string) {
  return dateFormat.format(new Date(date));
}

export function WorkspaceJobCharts({ activity }: { activity: DashboardJobDay[] }) {
  const [range, setRange] = useState(7);
  const days = activity.slice(-range).map((day) => ({
    ...day,
    total: STATES.reduce((sum, state) => sum + day[state.id], 0),
  }));
  const breakdown = STATES.map((state) => ({
    ...state,
    count: days.reduce((sum, day) => sum + day[state.id], 0),
  }));
  const total = breakdown.reduce((sum, state) => sum + state.count, 0);
  const step = Math.max(1, Math.ceil(Math.max(0, ...days.map((day) => day.total)) / 4));
  const maximum = step * 4;
  const firstDay = days[0];
  const lastDay = days[days.length - 1];

  return (
    <div className="grid gap-6 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
      <Card>
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold">Job activity</h2>
            <p className="mt-1 text-sm text-[hsl(var(--muted-foreground))]">
              Jobs created per day (UTC)
            </p>
          </div>
          <Select
            aria-label="Job chart date range"
            value={range}
            onChange={(event) => setRange(Number(event.target.value))}
          >
            <option value={7}>Last 7 days</option>
            <option value={30}>Last 30 days</option>
          </Select>
        </div>
        {total === 0 || !firstDay || !lastDay ? (
          <p className="mt-6 rounded-lg border border-dashed border-[hsl(var(--border))] p-5 text-sm text-[hsl(var(--muted-foreground))]">
            No jobs were created in this period.
          </p>
        ) : (
          <>
            <div aria-hidden="true" className="mt-5 grid grid-cols-[2.5rem_minmax(0,1fr)]">
              <div className="flex flex-col justify-between pr-2 text-right text-xs tabular-nums text-[hsl(var(--muted-foreground))]">
                {[4, 3, 2, 1, 0].map((tick) => (
                  <span key={tick}>{compactNumber.format(tick * step)}</span>
                ))}
              </div>
              <div className="relative my-2 h-40">
                <div className="absolute inset-0 flex flex-col justify-between">
                  {[0, 1, 2, 3, 4].map((line) => (
                    <div key={line} className="border-t border-[hsl(var(--border))]" />
                  ))}
                </div>
                <div className="relative flex h-full items-end gap-px px-1 sm:gap-1">
                  {days.map((day) => (
                    <div key={day.date} className="flex h-full min-w-0 flex-1 items-end justify-center">
                      <div
                        title={formatDate(day.date) + " · " + day.total.toLocaleString() + " jobs"}
                        className="w-full max-w-10 rounded-t-sm bg-[hsl(var(--primary))]"
                        style={{ height: day.total / maximum * 100 + "%" }}
                      />
                    </div>
                  ))}
                </div>
              </div>
              <div className="col-start-2 flex justify-between text-xs text-[hsl(var(--muted-foreground))]">
                <span>{formatDate(firstDay.date)}</span>
                <span>{formatDate(lastDay.date)}</span>
              </div>
            </div>
            <details className="mt-4 text-sm">
              <summary className="cursor-pointer font-medium text-[hsl(var(--primary))]">
                Show daily counts
              </summary>
              <table className="mt-2 w-full text-left text-sm">
                <caption className="sr-only">Jobs created per day in UTC</caption>
                <thead>
                  <tr>
                    <th scope="col">Date</th>
                    <th scope="col" className="text-right">Jobs created</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[hsl(var(--border))]">
                  {days.map((day) => (
                    <tr key={day.date}>
                      <th scope="row" className="py-1 font-normal">
                        <time dateTime={day.date}>{formatDate(day.date)}</time>
                      </th>
                      <td className="py-1 text-right tabular-nums">{day.total.toLocaleString()}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </details>
          </>
        )}
      </Card>

      <Card>
        <h2 className="text-base font-semibold">Job status</h2>
        <p className="mt-1 text-sm text-[hsl(var(--muted-foreground))]">
          Current status of jobs created in the selected period
        </p>
        <p className="mt-4 text-2xl font-semibold tabular-nums">
          {total.toLocaleString()} <span className="text-sm font-normal">total jobs</span>
        </p>
        <dl className="mt-4 space-y-3">
          {breakdown.map((state) => (
            <div key={state.id}>
              <div className="mb-1 flex justify-between gap-2 text-sm">
                <dt>{state.label}</dt>
                <dd className="font-medium tabular-nums">{state.count.toLocaleString()}</dd>
              </div>
              <div aria-hidden="true" className="h-1.5 overflow-hidden rounded-full bg-[hsl(var(--muted))]">
                <div
                  className={"h-full rounded-full " + state.color}
                  style={{ width: (total ? state.count / total * 100 : 0) + "%" }}
                />
              </div>
            </div>
          ))}
        </dl>
      </Card>
    </div>
  );
}
