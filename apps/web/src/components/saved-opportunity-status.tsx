"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { usePathname } from "next/navigation";

import { getSavedOpportunityIds, SavedOpportunitiesApiError } from "@/lib/saved-opportunities";
import { AUTH_LOGIN_EVENT, AUTH_LOGOUT_EVENT, SAVED_OPPORTUNITY_CHANGED_EVENT } from "@/lib/submissions";

export type SavedStatusState = "loading" | "ready" | "signed-out" | "error";

export function updateSavedOpportunityIds(
  savedIds: ReadonlySet<number>,
  competitionId: number,
  saved: boolean,
): Set<number> {
  const next = new Set(savedIds);
  if (saved) next.add(competitionId);
  else next.delete(competitionId);
  return next;
}

type SavedStatusContextValue = {
  state: SavedStatusState;
  savedIds: ReadonlySet<number>;
  authVersion: number;
  refresh: () => void;
  setSaved: (competitionId: number, saved: boolean) => void;
};

const SavedStatusContext = createContext<SavedStatusContextValue | null>(null);

export function resolveSavedStatus(
  state: SavedStatusState,
  savedIds: ReadonlySet<number>,
  competitionId: number,
): "checking" | "ready" | "saved" | "sign-in" | "status-error" {
  if (state === "loading") return "checking";
  if (state === "error") return "status-error";
  if (state === "signed-out") return "ready";
  return savedIds.has(competitionId) ? "saved" : "ready";
}

export function SavedOpportunityStatusProvider({
  apiBaseUrl,
  competitionIds,
  children,
}: {
  apiBaseUrl: string;
  competitionIds: readonly number[];
  children?: ReactNode;
}) {
  const pathname = usePathname();
  const idsKey = [...new Set(competitionIds)].sort((a, b) => a - b).join(",");
  const requestKey = `${pathname}|${idsKey}`;
  const ids = useMemo(() => idsKey ? idsKey.split(",").map(Number) : [], [idsKey]);
  const [requestState, setRequestState] = useState<SavedStatusState>("loading");
  const [loadedKey, setLoadedKey] = useState("");
  const [savedIds, setSavedIds] = useState<ReadonlySet<number>>(() => new Set());
  const [refreshVersion, setRefreshVersion] = useState(0);
  const [authVersion, setAuthVersion] = useState(0);
  const requestGeneration = useRef(0);

  const refresh = useCallback(() => {
    setLoadedKey("");
    setRefreshVersion((version) => version + 1);
  }, []);

  const setSaved = useCallback((competitionId: number, saved: boolean) => {
    setSavedIds((current) => updateSavedOpportunityIds(current, competitionId, saved));
    setRequestState("ready");
    setLoadedKey(requestKey);
  }, [requestKey]);

  useEffect(() => {
    let active = true;
    const generation = ++requestGeneration.current;
    if (ids.length === 0) return () => { active = false; };

    getSavedOpportunityIds(apiBaseUrl, ids).then((result) => {
      if (!active || generation !== requestGeneration.current) return;
      setSavedIds(result);
      setRequestState("ready");
      setLoadedKey(requestKey);
    }).catch((error: unknown) => {
      if (!active || generation !== requestGeneration.current) return;
      setSavedIds(new Set());
      setRequestState(error instanceof SavedOpportunitiesApiError && error.status === 401
        ? "signed-out"
        : "error");
      setLoadedKey(requestKey);
    });
    return () => { active = false; };
  }, [apiBaseUrl, ids, requestKey, refreshVersion]);

  useEffect(() => {
    const login = () => {
      setAuthVersion((version) => version + 1);
      refresh();
    };
    const logout = () => {
      requestGeneration.current += 1;
      setAuthVersion((version) => version + 1);
      setSavedIds(new Set());
      setRequestState("signed-out");
      setLoadedKey(requestKey);
    };
    const changed = (event: Event) => {
      const detail = (event as CustomEvent<{ competitionId?: unknown; saved?: unknown }>).detail;
      if (typeof detail?.competitionId === "number" && typeof detail.saved === "boolean") {
        setSaved(detail.competitionId, detail.saved);
      }
    };
    window.addEventListener(AUTH_LOGIN_EVENT, login);
    window.addEventListener(AUTH_LOGOUT_EVENT, logout);
    window.addEventListener(SAVED_OPPORTUNITY_CHANGED_EVENT, changed);
    return () => {
      window.removeEventListener(AUTH_LOGIN_EVENT, login);
      window.removeEventListener(AUTH_LOGOUT_EVENT, logout);
      window.removeEventListener(SAVED_OPPORTUNITY_CHANGED_EVENT, changed);
    };
  }, [requestKey, refresh, setSaved]);

  const state = ids.length === 0 ? "ready" : loadedKey === requestKey ? requestState : "loading";
  const emptySavedIds = useMemo(() => new Set<number>(), []);
  const visibleSavedIds = ids.length === 0 ? emptySavedIds : savedIds;
  const value = useMemo(() => ({ state, savedIds: visibleSavedIds, authVersion, refresh, setSaved }), [state, visibleSavedIds, authVersion, refresh, setSaved]);
  return <SavedStatusContext.Provider value={value}>{children}</SavedStatusContext.Provider>;
}

export function useSavedOpportunityStatus(): SavedStatusContextValue {
  const value = useContext(SavedStatusContext);
  if (!value) throw new Error("SaveOpportunityButton must be inside SavedOpportunityStatusProvider");
  return value;
}
