import type { Claim, Evidence, KnowledgeSnapshot } from "@/domain/types";

export type PublishedConflict = { id: string; claim?: Claim; evidence: Evidence[] };

/** The published facts a review card conflicts with, so a reviewer can compare both. */
export function findPublishedConflicts(
  ids: readonly string[],
  snapshot?: Pick<KnowledgeSnapshot, "claims" | "evidence">,
): PublishedConflict[] {
  const claims = new Map((snapshot?.claims ?? []).map((claim) => [claim.id, claim]));
  const sources = new Map((snapshot?.evidence ?? []).map((source) => [source.id, source]));
  return ids.map((id) => {
    const claim = claims.get(id);
    const evidence = (claim?.sourceIds ?? []).flatMap((sourceId) => {
      const source = sources.get(sourceId);
      return source ? [source] : [];
    });
    return { id, claim, evidence };
  });
}
