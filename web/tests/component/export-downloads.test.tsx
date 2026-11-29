import React from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ExportDownloadsProvider, useExportDownloads } from "@/components/ExportDownloads";
import type { JobItem } from "@/lib/api/types";

const job: JobItem = {
  id: "507f1f77bcf86cd799439011",
  workspace_id: "workspace",
  initiator_id: "owner",
  type: "export",
  state: "queued",
  progress: { processed: 0, succeeded: 0, failed: 0, total: 0 },
  params: {},
  created_at: "2026-11-29T00:00:00Z",
};

function RequestExport() {
  const { trackExport } = useExportDownloads();
  return <button onClick={() => trackExport(job)}>Start export</button>;
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  sessionStorage.clear();
});

it("downloads a completed queued export once after navigation and reload", async () => {
  vi.useFakeTimers();
  const toast = vi.fn();
  const downloads: string[] = [];
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    downloads.push(this.getAttribute("href") ?? "");
  });
  let state: JobItem["state"] = "running";
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) =>
    new Response(JSON.stringify(String(input).endsWith("/me") ? { principal_id: "owner" } : { ...job, state }), {
      headers: { "content-type": "application/json" },
    })
  );

  const page = render(
    <ExportDownloadsProvider toast={toast}>
      <RequestExport />
    </ExportDownloadsProvider>
  );
  fireEvent.click(screen.getByRole("button", { name: "Start export" }));
  page.unmount();
  render(<ExportDownloadsProvider toast={toast}><p>Another page</p></ExportDownloadsProvider>);

  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  expect(downloads).toEqual([]);
  state = "completed";
  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  expect(downloads).toEqual([`/api/backend/jobs/${job.id}/result`]);
  await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
  expect(downloads).toHaveLength(1);
});
