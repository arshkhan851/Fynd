import { SiteHeader } from "@/components/site-header";
import { CompetitionChangeWorkspace } from "@/components/competition-change-workspace";

export default function AdminCompetitionChangesPage() {
  return <><SiteHeader /><CompetitionChangeWorkspace admin apiBaseUrl={process.env.API_BASE_URL ?? ""} /></>;
}
