import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { WorkspaceJobCharts } from "@/components/WorkspaceJobCharts";
import type { DashboardJobDay } from "@/lib/api/types";

describe("WorkspaceJobCharts", () => {
  afterEach(cleanup);

  it("updates the job totals and daily counts when the range changes", () => {
    const days = Array.from({ length: 30 }, (_, index): DashboardJobDay => ({
      date: new Date(Date.UTC(2026, 10, index + 1)).toISOString().slice(0, 10),
      completed: index === 0 ? 11 : 0,
      failed: index === 29 ? 3 : 0,
      running: 0,
      queued: 0,
      cancelled: 0,
    }));
    render(<WorkspaceJobCharts activity={days} />);

    expect(screen.getByText("total jobs").parentElement).toHaveTextContent("3 total jobs");
    fireEvent.click(screen.getByText("Show daily counts"));
    const table = screen.getByRole("table", { name: "Jobs created per day in UTC" });
    expect(within(table).getAllByRole("row")).toHaveLength(8);

    fireEvent.change(screen.getByRole("combobox", { name: "Job chart date range" }), {
      target: { value: "30" },
    });
    expect(screen.getByText("total jobs").parentElement).toHaveTextContent("14 total jobs");
    expect(within(table).getAllByRole("row")).toHaveLength(31);
  });

  it("shows an empty state for a period without jobs", () => {
    render(<WorkspaceJobCharts activity={[]} />);
    expect(screen.getByText("No jobs were created in this period.")).toBeInTheDocument();
    expect(screen.getByText("total jobs").parentElement).toHaveTextContent("0 total jobs");
  });
});
