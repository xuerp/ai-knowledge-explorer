import type { Claim, Entity, Evidence } from "@/domain/types";
import { isLifecyclePredicate } from "@/domain/model-lifecycle";

export interface ModelAvailability {
  stage: "deprecated" | "retired";
  /** Last day the model can be called, when the provider published one. */
  usableUntil?: string;
  /** Days from today to the shutdown date; negative once it has passed. */
  daysLeft?: number;
  replacement?: Entity;
  sourceUrl?: string;
  verifiedAt?: string;
}

const DAY = 86_400_000;

/**
 * What a reader needs before relying on a deprecated or retired model: whether
 * it still works, until when, what replaces it and where that comes from.
 */
export function modelAvailability(
  entity: Entity,
  entities: readonly Entity[],
  claims: readonly Claim[],
  evidence: readonly Evidence[],
  today = new Date(),
): ModelAvailability | null {
  const release = entity.release;
  if (!release || (release.stage !== "deprecated" && release.stage !== "retired")) return null;
  const update = release.lifecycleUpdate;
  const lifecycleClaim = claims
    .filter((claim) => claim.entityId === entity.id && isLifecyclePredicate(claim.predicate))
    .sort((left, right) => (right.validFrom ?? "").localeCompare(left.validFrom ?? ""))[0];
  const claimSource = lifecycleClaim
    ? evidence.find(
        (item) => lifecycleClaim.sourceIds.includes(item.id) && item.type === "official",
      )
    : undefined;
  const until = release.retirementNotBefore;
  const start = Date.UTC(today.getUTCFullYear(), today.getUTCMonth(), today.getUTCDate());
  return {
    stage: release.stage,
    usableUntil: until,
    daysLeft: until ? Math.round((Date.parse(`${until}T00:00:00Z`) - start) / DAY) : undefined,
    replacement: entities.find(
      (item) => item.id === (release.replacementId ?? update?.replacementId ?? undefined),
    ),
    sourceUrl: update?.sourceUrl ?? claimSource?.url,
    verifiedAt: update?.appliedAt ?? release.lastVerifiedAt,
  };
}
