import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { apiFetch } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import type { JobItem, MeResponse } from "@/lib/api/types";
import type { ToastItem } from "./providers";

const STORAGE_KEY = "dc-pending-exports";
const POLL_INTERVAL_MS = 3000;

const ExportDownloadsContext = createContext<{
  trackExport: (job: JobItem) => void;
  clearExports: () => void;
}>({
  trackExport: () => {},
  clearExports: () => {},
});

export function useExportDownloads() {
  return useContext(ExportDownloadsContext);
}

function readPendingExports(): string[] {
  try {
    const stored: unknown = JSON.parse(sessionStorage.getItem(STORAGE_KEY) ?? "[]");
    return Array.isArray(stored)
      ? stored.filter((id): id is string => typeof id === "string" && /^[a-f0-9]{24}$/.test(id))
      : [];
  } catch {
    return [];
  }
}

export function downloadExport(id: string) {
  const link = document.createElement("a");
  link.href = `/api/backend/jobs/${encodeURIComponent(id)}/result`;
  link.download = "";
  document.body.append(link);
  link.click();
  link.remove();
}

export function ExportDownloadsProvider({
  children,
  toast,
}: {
  children: React.ReactNode;
  toast: (message: Omit<ToastItem, "id">) => void;
}) {
  const [initialQueue] = useState(readPendingExports);
  const queue = useRef(initialQueue);

  const setQueue = useCallback((ids: string[]) => {
    queue.current = ids;
    try {
      sessionStorage.setItem(STORAGE_KEY, JSON.stringify(ids));
    } catch {
      // Keep tracking in memory when browser storage is unavailable.
    }
  }, []);

  const clearExports = useCallback(() => setQueue([]), [setQueue]);
  const finishExport = useCallback((job: JobItem) => {
    if (job.state === "completed") {
      downloadExport(job.id);
      toast({ title: "Export ready", description: "Download started.", variant: "success" });
    } else if (job.state === "failed") {
      toast({ title: "Export failed", description: job.error_summary ?? undefined, variant: "error" });
    } else if (job.state === "cancelled") {
      toast({ title: "Export cancelled" });
    }
  }, [toast]);

  const trackExport = useCallback((job: JobItem) => {
    if (job.state === "queued" || job.state === "running") {
      if (!queue.current.includes(job.id)) {
        setQueue([...queue.current, job.id]);
        toast({ title: "Preparing download", description: "The file will download when the export is ready." });
      }
    } else {
      finishExport(job);
    }
  }, [finishExport, setQueue, toast]);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let timer: number;
    const remove = (id: string) => setQueue(queue.current.filter((item) => item !== id));
    const schedule = () => { timer = window.setTimeout(poll, POLL_INTERVAL_MS); };

    async function poll() {
      const id = queue.current[0];
      if (!id) {
        schedule();
        return;
      }
      try {
        const job = await apiFetch<JobItem>(`/jobs/${id}`, { signal });
        if (signal.aborted || !queue.current.includes(id)) return;
        if (job.state === "queued" || job.state === "running") {
          setQueue([...queue.current.filter((item) => item !== id), id]);
          return;
        }
        if (job.type === "export" && job.state === "completed") {
          // The tab may have switched accounts since the job was submitted.
          const me = await apiFetch<MeResponse>("/me", { signal });
          if (signal.aborted || !queue.current.includes(id)) return;
          if (me.principal_id !== job.initiator_id) {
            remove(id);
            return;
          }
        }
        remove(id);
        if (job.type === "export") finishExport(job);
      } catch (error) {
        if (signal.aborted || !queue.current.includes(id)) return;
        if (error instanceof ApiError && error.status === 401) {
          clearExports();
        } else if (error instanceof ApiError && [403, 404].includes(error.status)) {
          remove(id);
          toast({ title: "Automatic download unavailable", description: "Check the export in Jobs.", variant: "error" });
        } else {
          setQueue([...queue.current.filter((item) => item !== id), id]);
        }
      } finally {
        if (!signal.aborted) schedule();
      }
    }

    schedule();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [clearExports, finishExport, setQueue, toast]);

  return (
    <ExportDownloadsContext.Provider value={{ trackExport, clearExports }}>
      {children}
    </ExportDownloadsContext.Provider>
  );
}
