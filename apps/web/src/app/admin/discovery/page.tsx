import { DiscoveryReview } from "@/components/discovery-review";
import { SiteHeader } from "@/components/site-header";

export default function DiscoveryReviewPage() {
  return <><SiteHeader /><DiscoveryReview apiBaseUrl={process.env.API_BASE_URL ?? ""} /></>;
}
