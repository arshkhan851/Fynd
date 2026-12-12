"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";

// Refresh server facts after another tab may have approved a lifecycle change.
export function RefreshOnReturn() {
  const router = useRouter();
  useEffect(() => {
    const refresh = () => { if (document.visibilityState === "visible") router.refresh(); };
    window.addEventListener("focus", refresh);
    window.addEventListener("pageshow", refresh);
    return () => {
      window.removeEventListener("focus", refresh);
      window.removeEventListener("pageshow", refresh);
    };
  }, [router]);
  return null;
}
