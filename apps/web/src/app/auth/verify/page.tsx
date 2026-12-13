import Link from "next/link";
import { Suspense } from "react";
import { SiteHeader } from "@/components/site-header";
import { MagicLinkVerifier } from "@/components/magic-link-verifier";

type Props = { searchParams: Promise<{ token?: string | string[] }> };

export default function VerifyPage(props: Props) {
  return <><SiteHeader /><Suspense fallback={<p role="status">Loading sign-in link…</p>}><VerifyContent {...props} /></Suspense></>;
}

async function VerifyContent({ searchParams }: Props) {
  const params = await searchParams;
  const token = typeof params.token === "string" ? params.token : "";
  return token ? <MagicLinkVerifier apiBaseUrl={process.env.API_BASE_URL ?? ""} token={token} /> : <main className="page-shell auth-page"><div className="state-panel state-panel--error"><h1>Sign-in link unavailable</h1><p>This sign-in link is missing its token.</p><Link className="button-link submission-inline-link" href="/login">Request a new link</Link></div></main>;
}
