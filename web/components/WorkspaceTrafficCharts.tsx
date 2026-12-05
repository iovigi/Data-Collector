import { Activity, Radio } from "lucide-react";
import { Card } from "@/components/ui/primitives";
import type { DashboardTraffic } from "@/lib/api/types";

const timeFormat = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
const rateFormat = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
const readColor = "hsl(var(--primary))";
const writeColor = "hsl(var(--success))";

function formatTime(date: string) {
  return timeFormat.format(new Date(date));
}

export function WorkspaceTrafficCharts({ traffic }: { traffic: DashboardTraffic }) {
  const { series, bucket_seconds: seconds } = traffic;
  const reads = series.reduce((total, point) => total + point.reads, 0);
  const writes = series.reduce((total, point) => total + point.writes, 0);
  const total = reads + writes;
  const last = series.at(-1);
  const step = Math.max(0.1, Math.ceil(Math.max(0, ...series.map((p) => p.reads + p.writes)) / seconds * 2.5) / 10);
  const durationMinutes = series.length * seconds / 60;

  return (
    <div className="grid gap-4 xl:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
      <Card>
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h3 className="flex items-center gap-2 text-base font-semibold">
              <Activity aria-hidden="true" size={17} className="text-[hsl(var(--primary))]" />
              API throughput
            </h3>
            <p className="mt-1 text-sm text-[hsl(var(--muted-foreground))]">
              Successful requests per second · Last {durationMinutes} min
            </p>
          </div>
          <div className="flex gap-4 text-xs text-[hsl(var(--muted-foreground))]">
            <span className="flex items-center gap-1.5"><i className="size-2 rounded-full bg-[hsl(var(--primary))]" /> Reads</span>
            <span className="flex items-center gap-1.5"><i className="size-2 rounded-full bg-[hsl(var(--success))]" /> Writes</span>
          </div>
        </div>
        <p className="mt-4 text-3xl font-semibold tabular-nums">
          {rateFormat.format(last ? (last.reads + last.writes) / seconds : 0)}
          <span className="ml-2 text-sm font-normal text-[hsl(var(--muted-foreground))]">req/s</span>
        </p>
        <div aria-hidden="true" className="mt-4 grid grid-cols-[2.5rem_minmax(0,1fr)]">
          <div className="flex flex-col justify-between pr-2 text-right text-xs tabular-nums text-[hsl(var(--muted-foreground))]">
            {[4, 3, 2, 1, 0].map((tick) => <span key={tick}>{rateFormat.format(tick * step)}</span>)}
          </div>
          <div className="relative my-2 h-36">
            <div className="absolute inset-0 flex flex-col justify-between">
              {[4, 3, 2, 1, 0].map((tick) => <div key={tick} className="border-t border-[hsl(var(--border))]" />)}
            </div>
            <div className="relative flex h-full gap-px px-1 sm:gap-1">
              {series.map((point) => (
                <div
                  key={point.start}
                  className="flex min-w-0 flex-1 flex-col-reverse"
                  title={`${formatTime(point.start)} · ${point.reads} reads, ${point.writes} writes`}
                >
                  <div className="bg-[hsl(var(--primary))]" style={{ height: `${100 * point.reads / (step * 4 * seconds)}%` }} />
                  <div className="bg-[hsl(var(--success))]" style={{ height: `${100 * point.writes / (step * 4 * seconds)}%` }} />
                </div>
              ))}
            </div>
          </div>
          <div className="col-start-2 flex justify-between text-xs text-[hsl(var(--muted-foreground))]">
            {series[0] && <span>{formatTime(series[0].start)}</span>}
            {last && <span>{formatTime(last.start)}</span>}
          </div>
        </div>
        {total > 0 ? (
          <details className="mt-3 text-sm">
            <summary className="cursor-pointer font-medium text-[hsl(var(--primary))]">Show request counts</summary>
            <div className="mt-2 max-h-60 overflow-auto">
              <table className="w-full text-left tabular-nums">
                <caption className="sr-only">Successful requests in {seconds}-second intervals</caption>
                <thead><tr><th scope="col">Time</th><th scope="col">Reads</th><th scope="col">Writes</th></tr></thead>
                <tbody className="divide-y divide-[hsl(var(--border))]">
                  {series.map((point) => (
                    <tr key={point.start}>
                      <th scope="row" className="py-1 font-normal"><time dateTime={point.start}>{new Date(point.start).toLocaleTimeString()}</time></th>
                      <td>{point.reads.toLocaleString()}</td>
                      <td>{point.writes.toLocaleString()}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
        ) : (
          <p className="mt-3 text-sm text-[hsl(var(--muted-foreground))]">No measured requests in this period.</p>
        )}
      </Card>

      <Card>
        <h3 className="flex items-center gap-2 text-base font-semibold">
          <Radio aria-hidden="true" size={17} className="text-[hsl(var(--success))]" />
          Active API clients
        </h3>
        <p className="mt-1 text-sm text-[hsl(var(--muted-foreground))]">
          Distinct users and API keys in the last {traffic.active_window_seconds} sec
        </p>
        <p className="mt-4 text-3xl font-semibold tabular-nums">{traffic.active_clients.toLocaleString()}</p>
        <div className="mt-5 border-t border-[hsl(var(--border))] pt-4">
          <h4 className="text-sm font-semibold">Request mix · Last {durationMinutes} min</h4>
          <div className="mt-3 flex items-center gap-4">
            <div
              aria-hidden="true"
              className="grid size-20 shrink-0 place-items-center rounded-full"
              style={{ background: total ? `conic-gradient(${readColor} ${reads / total * 100}%, ${writeColor} 0)` : "hsl(var(--muted))" }}
            >
              <div className="grid size-15 place-items-center rounded-full bg-[hsl(var(--surface-elevated))] text-sm font-semibold tabular-nums">
                {new Intl.NumberFormat(undefined, { notation: "compact" }).format(total)}
              </div>
            </div>
            <dl className="flex-1 space-y-2 text-sm">
              <div className="flex justify-between gap-2"><dt>Reads</dt><dd className="tabular-nums">{reads.toLocaleString()}</dd></div>
              <div className="flex justify-between gap-2"><dt>Writes</dt><dd className="tabular-nums">{writes.toLocaleString()}</dd></div>
            </dl>
          </div>
        </div>
      </Card>
    </div>
  );
}
