import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { PIPELINE_STATUSES, PipelineRequestGate, type PipelineEntry } from "@/lib/pipeline";
import { PipelineListView, type PipelineListState } from "./pipeline-list";

const summary = {
  id: 41,
  title: "Campus Design Challenge",
  registration_deadline_on: "2026-12-01",
  registration_deadline_at: null,
  event_starts_on: "2026-12-10",
  event_starts_at: null,
  event_ends_on: "2026-12-12",
  event_ends_at: null,
  organizer_names: ["Student Design Society"],
};

const entry: PipelineEntry = {
  id: "b05dd746-6952-4c05-a20d-6a9ae3dfe392",
  competition_id: 41,
  status: "preparing",
  revision: 2,
  note: null,
  archived_at: null,
  created_at: "2026-11-20T10:00:00Z",
  updated_at: "2026-11-20T10:00:00Z",
  competition: summary,
};

function render(state: PipelineListState, offset = 0): string {
  return renderToStaticMarkup(createElement(PipelineListView, {
    state,
    status: "",
    offset,
    onStatusChange: () => undefined,
    onOffsetChange: () => undefined,
    onRetry: () => undefined,
  }));
}

describe("Pipeline list view", () => {
  it("renders an accessible loading state", () => {
    const html = render({ kind: "loading" });
    expect(html).toContain('role="status"');
    expect(html).toContain("Loading your Pipeline");
  });

  it("renders signed-out guidance with a return path", () => {
    const html = render({ kind: "signed-out" });
    expect(html).toContain("Sign in to view your Pipeline");
    expect(html).toContain('href="/login?next=%2Fpipeline"');
  });

  it("renders API failures and a retry control", () => {
    const html = render({ kind: "error", message: "Could not reach the API" });
    expect(html).toContain('role="alert"');
    expect(html).toContain("Could not reach the API");
    expect(html).toContain("Retry</button>");
  });

  it("shows all backend-supported status filters", () => {
    const html = render({ kind: "loading" });
    for (const status of PIPELINE_STATUSES) {
      expect(html).toContain(`value="${status}"`);
    }
  });

  it("renders a public summary, organizer and date fields", () => {
    const html = render({ kind: "ready", items: [entry], total: 1, limit: 20 });
    expect(html).toContain('href="/competitions/41"');
    expect(html).toContain("Campus Design Challenge");
    expect(html).toContain("Organized by Student Design Society");
    expect(html).toContain("Deadline: 2026-12-01");
    expect(html).toContain("Event starts: 2026-12-10");
    expect(html).toContain("Event ends: 2026-12-12");
    expect(html).toContain("Your status: Preparing");
  });

  it("retains an orphaned entry and describes the unavailable listing", () => {
    const html = render({ kind: "ready", items: [{ ...entry, competition_id: null, competition: null }], total: 1, limit: 20 });
    expect(html).toContain("Opportunity no longer available");
    expect(html).toContain("Your Pipeline record remains here");
    expect(html).toContain("Your status: Preparing");
  });

  it("renders an empty filtered result", () => {
    const html = render({ kind: "ready", items: [], total: 0, limit: 20 });
    expect(html).toContain("No pipeline entries match");
    expect(html).toContain('href="/#competitions"');
  });

  it("shows correct pagination bounds and disables unavailable directions", () => {
    const state: PipelineListState = { kind: "ready", items: [entry], total: 21, limit: 20 };
    const firstPage = render(state, 0);
    expect(firstPage).toContain("Showing 1 to 1 of 21");
    expect(firstPage).toMatch(/<button disabled=""[^>]*>Previous<\/button>/);
    expect(firstPage).toContain(">Next</button>");

    const lastPage = render({ ...state, total: 21 }, 20);
    expect(lastPage).toContain("Showing 21 to 21 of 21");
    expect(lastPage).toMatch(/<button disabled=""[^>]*>Next<\/button>/);
  });
});

describe("Pipeline request session gate", () => {
  it("invalidates an in-flight response on logout, login and unmount", () => {
    const gate = new PipelineRequestGate();
    const requestBeforeLogout = gate.begin();
    gate.invalidate();
    expect(gate.isCurrent(requestBeforeLogout)).toBe(false);

    const requestBeforeLogin = gate.begin();
    gate.invalidate();
    expect(gate.isCurrent(requestBeforeLogin)).toBe(false);

    const requestBeforeUnmount = gate.begin();
    gate.invalidate();
    expect(gate.isCurrent(requestBeforeUnmount)).toBe(false);
  });

  it("allows only the newest page or filter request to update state", () => {
    const gate = new PipelineRequestGate();
    const firstPage = gate.begin();
    const nextPage = gate.begin();
    expect(gate.isCurrent(firstPage)).toBe(false);
    expect(gate.isCurrent(nextPage)).toBe(true);
  });
});
