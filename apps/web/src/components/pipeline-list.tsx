"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import {
  listPipeline,
  PipelineApiError,
  PipelineRequestGate,
  PIPELINE_STATUSES,
  type PipelineEntry,
  type PipelineStatus,
} from "@/lib/pipeline";
import { AUTH_LOGIN_EVENT, AUTH_LOGOUT_EVENT } from "@/lib/submissions";

const PAGE_SIZE = 20;
const labels: Record<PipelineStatus, string> = {
  considering: "Considering",
  preparing: "Preparing",
  registered: "Registered",
  participating: "Participating",
  completed: "Completed",
  not_pursuing: "Not pursuing",
};

export type PipelineListState =
  | { kind: "loading" }
  | { kind: "signed-out" }
  | { kind: "error"; message: string }
  | { kind: "ready"; items: PipelineEntry[]; total: number; limit: number };

function displayDate(value: string | null): string | null {
  return value ? value.slice(0, 10) : null;
}

export function PipelineListView({
  state,
  status,
  offset,
  onStatusChange,
  onOffsetChange,
  onRetry,
}: {
  state: PipelineListState;
  status: PipelineStatus | "";
  offset: number;
  onStatusChange: (status: PipelineStatus | "") => void;
  onOffsetChange: (offset: number) => void;
  onRetry: () => void;
}) {
  return (
    <main className="page-shell submission-page pipeline-page">
      <p className="eyebrow">Your account</p>
      <h1 className="editorial-heading">My Pipeline</h1>
      <p className="pipeline-intro">
        Track the competitions you are considering or taking part in. Statuses are recorded by you.
      </p>

      <label className="filter-field pipeline-filter">
        <span>Filter by status</span>
        <select
          value={status}
          onChange={(event) => onStatusChange(event.target.value as PipelineStatus | "")}
        >
          <option value="">All statuses</option>
          {PIPELINE_STATUSES.map((value) => (
            <option key={value} value={value}>{labels[value]}</option>
          ))}
        </select>
      </label>

      {state.kind === "loading" && (
        <div role="status" className="state-panel">Loading your Pipeline...</div>
      )}

      {state.kind === "signed-out" && (
        <div role="status" className="state-panel">
          <h2>Sign in to view your Pipeline</h2>
          <p>Your private participation tracking is available after you sign in.</p>
          <Link className="button-link submission-inline-link" href="/login?next=%2Fpipeline">
            Sign in
          </Link>
        </div>
      )}

      {state.kind === "error" && (
        <div role="alert" className="state-panel state-panel--error">
          <p>{state.message}</p>
          <button className="filter-submit" onClick={onRetry} type="button">Retry</button>
        </div>
      )}

      {state.kind === "ready" && state.items.length === 0 && (
        <div role="status" className="state-panel">
          <h2>No pipeline entries match</h2>
          <p>Add a competition to your Pipeline when you want to track your participation.</p>
          <Link className="filter-clear" href="/#competitions">Explore competitions</Link>
        </div>
      )}

      {state.kind === "ready" && state.items.length > 0 && (
        <>
          <ul className="submission-list pipeline-list">
            {state.items.map((item) => (
              <li key={item.id}>
                <article className="pipeline-entry">
                  {item.competition ? (
                    <>
                      <h2>
                        <Link href={`/competitions/${item.competition.id}`}>
                          {item.competition.title}
                        </Link>
                      </h2>
                      {item.competition.organizer_names.length > 0 && (
                        <p>Organized by {item.competition.organizer_names.join(", ")}</p>
                      )}
                      {[
                        ["Deadline", displayDate(item.competition.registration_deadline_on ?? item.competition.registration_deadline_at)],
                        ["Event starts", displayDate(item.competition.event_starts_on ?? item.competition.event_starts_at)],
                        ["Event ends", displayDate(item.competition.event_ends_on ?? item.competition.event_ends_at)],
                      ].map(([label, value]) => value && <p key={label}>{label}: {value}</p>)}
                    </>
                  ) : (
                    <>
                      <h2>Opportunity no longer available</h2>
                      <p>This listing is no longer public. Your Pipeline record remains here.</p>
                    </>
                  )}
                  <p className="pipeline-status">Your status: {labels[item.status]}</p>
                </article>
              </li>
            ))}
          </ul>
          <nav aria-label="Pipeline pages" className="competition-pagination">
            <button
              disabled={offset === 0}
              onClick={() => onOffsetChange(Math.max(0, offset - state.limit))}
              type="button"
            >Previous</button>
            <span>
              Showing {offset + 1} to {Math.min(offset + state.items.length, state.total)} of {state.total}
            </span>
            <button
              disabled={offset + state.limit >= state.total}
              onClick={() => onOffsetChange(offset + state.limit)}
              type="button"
            >Next</button>
          </nav>
        </>
      )}
    </main>
  );
}

export function PipelineList({ apiBaseUrl }: { apiBaseUrl: string }) {
  const [status, setStatus] = useState<PipelineStatus | "">("");
  const [offset, setOffset] = useState(0);
  const [retry, setRetry] = useState(0);
  const [state, setState] = useState<PipelineListState>({ kind: "loading" });
  const gate = useRef(new PipelineRequestGate());
  const controller = useRef<AbortController | null>(null);

  useEffect(() => {
    const requestGate = gate.current;
    const requestId = requestGate.begin();
    const requestController = new AbortController();
    controller.current = requestController;

    listPipeline(apiBaseUrl, {
      limit: PAGE_SIZE,
      offset,
      status: status || undefined,
      signal: requestController.signal,
    })
      .then((page) => {
        if (requestGate.isCurrent(requestId)) {
          setState({ kind: "ready", items: page.items, total: page.total, limit: page.limit });
        }
      })
      .catch((error: unknown) => {
        if (!requestGate.isCurrent(requestId)) return;
        setState(
          error instanceof PipelineApiError && error.status === 401
            ? { kind: "signed-out" }
            : {
                kind: "error",
                message: error instanceof Error ? error.message : "Pipeline is unavailable.",
              },
        );
      });

    return () => {
      requestGate.invalidate();
      requestController.abort();
      if (controller.current === requestController) controller.current = null;
    };
  }, [apiBaseUrl, offset, retry, status]);

  useEffect(() => {
    const logout = () => {
      gate.current.invalidate();
      controller.current?.abort();
      controller.current = null;
      setState({ kind: "signed-out" });
    };
    const login = () => {
      gate.current.invalidate();
      controller.current?.abort();
      controller.current = null;
      setState({ kind: "loading" });
      setOffset(0);
      setRetry((value) => value + 1);
    };

    window.addEventListener(AUTH_LOGOUT_EVENT, logout);
    window.addEventListener(AUTH_LOGIN_EVENT, login);
    return () => {
      window.removeEventListener(AUTH_LOGOUT_EVENT, logout);
      window.removeEventListener(AUTH_LOGIN_EVENT, login);
    };
  }, []);

  return (
    <PipelineListView
      state={state}
      status={status}
      offset={offset}
      onStatusChange={(value) => {
        setState({ kind: "loading" });
        setStatus(value);
        setOffset(0);
      }}
      onOffsetChange={(value) => {
        setState({ kind: "loading" });
        setOffset(value);
      }}
      onRetry={() => {
        setState({ kind: "loading" });
        setRetry((value) => value + 1);
      }}
    />
  );
}
