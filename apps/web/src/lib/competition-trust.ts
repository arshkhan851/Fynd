// These are server facts, not dates or verification claims inferred by the UI.
export type CompetitionTrust = {
  publication_state?: "unpublished" | "published" | "cancelled" | "removed";
  availability?: "published" | "cancelled" | "unavailable";
  verification_status?: "unknown" | "needs_review" | "source_checked";
  last_verified_at?: string | null;
  deadline_precision?: "timestamp" | "date" | "unknown";
};

export function availabilityLabel(item: CompetitionTrust): string {
  if (item.availability === "cancelled") return "Cancelled — this competition is no longer active.";
  if (item.availability === "unavailable") return "Unavailable — this listing has been withdrawn from public view.";
  if (item.availability === "published") return "Published";
  return "Availability could not be verified. Reload before proceeding.";
}
