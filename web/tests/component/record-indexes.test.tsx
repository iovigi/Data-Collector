import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import CollectionIndexesPage from "@/app/w/[workspaceId]/collections/[collectionId]/indexes/page";

vi.mock("@/components/layout/AppShell", () => ({
  AppShell: ({ children }: { children: ReactNode }) => children,
}));

const INDEX_PATH = "/api/backend/collections/contacts/indexes";
const INDEX = "dcix_records_test";

function json(body: unknown) {
  return new Response(JSON.stringify(body), { headers: { "content-type": "application/json" } });
}

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/w/test/collections/contacts/indexes"]}>
        <Routes>
          <Route path="/w/:workspaceId/collections/:collectionId/indexes" element={<CollectionIndexesPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("previews and confirms a compound index and renders execution diagnostics", async () => {
  const calls: Record<string, unknown>[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const path = String(input);
    if (path.endsWith("/capabilities")) return json({ scopes: ["indexes:read", "indexes:manage"] });
    if (path.endsWith("/collections/contacts")) return json({ slug: "leads-contact-v2" });
    if (path === INDEX_PATH && init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      calls.push(body);
      return json({ name: INDEX, confirmation_token: "confirmation", expires_in_seconds: 300 });
    }
    if (path === INDEX_PATH + "/explain") {
      expect(JSON.parse(String(init?.body)).execution_stats).toBe(true);
      return json({
        COLLSCAN: false, IXSCAN: true, blocking_sort: false, timed_out: false,
        stages: [{ stage: "IXSCAN", indexName: INDEX, depth: 0 }],
        executionTimeMillis: 1, totalDocsExamined: 26, totalKeysExamined: 26, nReturned: 26,
      });
    }
    return json({ items: [], physical_collection: "records" });
  });
  renderPage();
  fireEvent.change(await screen.findByLabelText("Field 1"), { target: { value: "business_key" } });
  fireEvent.click(screen.getByRole("button", { name: "Add key" }));
  fireEvent.change(screen.getByLabelText("Field 2"), { target: { value: "created_at" } });
  fireEvent.change(screen.getByLabelText("Direction 2"), { target: { value: "desc" } });
  fireEvent.click(screen.getByRole("button", { name: "Preview index" }));
  await screen.findByRole("dialog");
  expect(calls).toEqual([{ name: "records", dry_run: true, keys: [
    { field: "business_key", direction: "asc" }, { field: "created_at", direction: "desc" },
  ] }]);
  fireEvent.click(screen.getByRole("button", { name: "Build index" }));
  expect(await screen.findByText("Index created.")).toBeInTheDocument();
  expect(calls[1]).toMatchObject({ dry_run: false, confirmation_token: "confirmation" });

  fireEvent.click(screen.getByLabelText("Run a bounded page and collect execution statistics"));
  fireEvent.click(screen.getByRole("button", { name: "Explain query" }));
  expect(await screen.findByText("IXSCAN · " + INDEX)).toBeInTheDocument();
});

it("hides mutation controls for a diagnostics-only user", async () => {
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const path = String(input);
    if (path.endsWith("/capabilities")) return json({ scopes: ["indexes:read"] });
    if (path.endsWith("/collections/contacts")) return json({ slug: "leads-contact-v2" });
    return json({ physical_collection: "records", items: [{
      name: INDEX, scope: "active_collection", can_drop: true,
      keys: [{ field: "data.business_key", direction: 1 }],
    }] });
  });
  renderPage();
  await screen.findByText(INDEX);
  await waitFor(() => expect(screen.queryByRole("button", { name: "Preview index" })).toBeNull());
  expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();
});
