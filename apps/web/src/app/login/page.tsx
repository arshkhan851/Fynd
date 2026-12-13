import type { Metadata } from "next";
import { Suspense } from "react";

import { LoginForm } from "@/components/login-form";
import { SiteHeader } from "@/components/site-header";
import { APP_NAME } from "@/lib/config";

export const metadata: Metadata = { title: `Sign in — ${APP_NAME}` };

type Props = { searchParams: Promise<{ next?: string | string[] }> };

export default function LoginPage(props: Props) {
  return <><SiteHeader /><Suspense fallback={<p role="status">Loading sign-in…</p>}><LoginContent {...props} /></Suspense></>;
}

async function LoginContent({ searchParams }: Props) {
  const { next } = await searchParams;
  return <LoginForm apiBaseUrl={process.env.API_BASE_URL ?? ""} next={typeof next === "string" ? next : undefined} />;
}
