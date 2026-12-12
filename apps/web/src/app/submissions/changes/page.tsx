import { SiteHeader } from "@/components/site-header";
import { CompetitionChangeWorkspace } from "@/components/competition-change-workspace";

export default function CompetitionChangesPage() {
  return <><SiteHeader /><CompetitionChangeWorkspace apiBaseUrl={process.env.API_BASE_URL ?? ""} /></>;
}
