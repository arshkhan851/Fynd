"use client";

import Link from "next/link";
import { useRef, useState } from "react";

import { resolveSavedStatus, useSavedOpportunityStatus } from "./saved-opportunity-status";
import {
  saveOpportunity,
  SavedOpportunitiesApiError,
} from "../lib/saved-opportunities";

export type SaveOpportunityButtonState =
  | { type: "checking" }
  | { type: "status-error" }
  | { type: "ready" }
  | { type: "saving" }
  | { type: "saved" }
  | { type: "sign-in" }
  | { type: "error"; message: string };

export async function performSaveOpportunity(
  apiBaseUrl: string,
  competitionId: number,
): Promise<Exclude<SaveOpportunityButtonState, { type: "ready" | "saving" }>> {
  try {
    await saveOpportunity(apiBaseUrl, competitionId);
    return { type: "saved" };
  } catch (error: unknown) {
    if (error instanceof SavedOpportunitiesApiError && error.status === 401) {
      return { type: "sign-in" };
    }
    return {
      type: "error",
      message:
        error instanceof Error
          ? error.message
          : "Could not save this opportunity. Please try again.",
    };
  }
}

export function SaveOpportunityButtonView({
  competitionId,
  state,
  onSave,
  onRetry,
}: {
  competitionId: number;
  state: SaveOpportunityButtonState;
  onSave: () => void;
  onRetry?: () => void;
}) {
  if (state.type === "sign-in") {
    const returnTo = `/competitions/${competitionId}`;
    return (
      <div className="save-opportunity-control">
        <Link
          className="editorial-link"
          href={`/login?next=${encodeURIComponent(returnTo)}`}
        >
          Sign in to save
        </Link>
        <p className="save-opportunity-note">
          After signing in, return here and choose Save again.
        </p>
      </div>
    );
  }

  if (state.type === "checking") {
    return <p className="save-opportunity-note" role="status">Checking saved statusâ€¦</p>;
  }

  if (state.type === "status-error") {
    return (
      <div className="save-opportunity-control">
        <p className="save-opportunity-note field-error" role="alert">Could not check whether this opportunity is saved.</p>
        <button className="text-button" onClick={onRetry} type="button">Retry</button>
      </div>
    );
  }

  return (
    <div className="save-opportunity-control">
      <button
        aria-busy={state.type === "saving"}
        className="filter-submit save-opportunity-button"
        disabled={state.type === "saving" || state.type === "saved"}
        onClick={onSave}
        type="button"
      >
        {state.type === "saving"
          ? "Saving…"
          : state.type === "saved"
            ? "Saved"
            : "Save opportunity"}
      </button>
      {state.type === "saved" && (
        <p className="save-opportunity-note" role="status">
          Added to your saved opportunities.
        </p>
      )}
      {state.type === "error" && (
        <p className="save-opportunity-note field-error" role="alert">
          {state.message}
        </p>
      )}
    </div>
  );
}

export function SaveOpportunityButton({
  competitionId,
  apiBaseUrl,
}: {
  competitionId: number;
  apiBaseUrl: string;
}) {
  const status = useSavedOpportunityStatus();
  const [actionState, setActionState] = useState<{
    state: SaveOpportunityButtonState;
    authVersion: number;
  } | null>(null);
  const requestInFlight = useRef(false);
  const hydratedState = resolveSavedStatus(status.state, status.savedIds, competitionId);
  const currentAction = actionState?.authVersion === status.authVersion ? actionState.state : null;
  const state: SaveOpportunityButtonState = currentAction &&
    currentAction.type !== "saved" && currentAction.type !== "ready"
    ? currentAction
    : hydratedState === "checking" ? { type: "checking" }
      : hydratedState === "status-error" ? { type: "status-error" }
        : hydratedState === "saved" ? { type: "saved" }
          : { type: "ready" };

  async function handleSave() {
    if (requestInFlight.current || state.type === "saved") return;
    requestInFlight.current = true;
    setActionState({ state: { type: "saving" }, authVersion: status.authVersion });
    try {
      const result = await performSaveOpportunity(apiBaseUrl, competitionId);
      if (result.type === "saved") {
        status.setSaved(competitionId, true);
        setActionState(null);
      } else {
        setActionState({ state: result, authVersion: status.authVersion });
      }
    } finally {
      requestInFlight.current = false;
    }
  }

  return (
    <SaveOpportunityButtonView
      competitionId={competitionId}
      state={state}
      onRetry={status.refresh}
      onSave={() => void handleSave()}
    />
  );
}
