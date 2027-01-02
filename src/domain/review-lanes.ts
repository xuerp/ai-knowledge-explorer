import { findClaimLifecycleMatches } from "@/domain/claim-lifecycle";
import { isRetiredModelOutdatedFact, type ModelLifecycleStage } from "@/domain/model-lifecycle";
import { assessReviewItem } from "@/domain/review-priority";
import type { ReviewQueueItem } from "@/services/admin-api";

export type ReviewLane =
  | "no-rule-issue"
  | "duplicate"
  | "possible-update"
  | "high-risk"
  | "invalid"
  | "retired"
  | "needs-anchor"
  | "stale";

function normalize(value?: string) {
  return (value ?? "").trim().toLocaleLowerCase().replaceAll(/\s+/g, " ");
}

function hasAnchoredExcerpt(item: ReviewQueueItem) {
  const subject = normalize(item.claim.subject);
  const objectOrValue = normalize(item.claim.objectOrValue);
  return Boolean(
    subject &&
    objectOrValue &&
    item.evidenceItems.some((evidence) => {
      const excerpt = normalize(evidence.sourceExcerpt);
      return excerpt.includes(subject) && excerpt.includes(objectOrValue);
    }),
  );
}

export function classifyReviewLane(
  item: ReviewQueueItem,
  history: readonly ReviewQueueItem[],
  now: Date = new Date(),
  stages: ReadonlyMap<string, ModelLifecycleStage> = new Map(),
): ReviewLane {
  const assessment = assessReviewItem(item, now);
  if (!item.entityId || item.evidenceItems.length === 0) {
    return "invalid";
  }
  if (isRetiredModelOutdatedFact(item, stages)) {
    return "retired";
  }
  if (!hasAnchoredExcerpt(item)) {
    return "needs-anchor";
  }
  if (assessment.freshness === "stale") {
    return "stale";
  }

  const lifecycleMatches = findClaimLifecycleMatches(item, history);
  if (lifecycleMatches.some((match) => match.relationship === "duplicate")) {
    return "duplicate";
  }
  if (lifecycleMatches.some((match) => match.relationship === "update")) {
    return "possible-update";
  }
  if (assessment.risk === "high") {
    return "high-risk";
  }
  return "no-rule-issue";
}

export function reviewLaneCounts(
  items: readonly ReviewQueueItem[],
  history: readonly ReviewQueueItem[],
  now: Date = new Date(),
  stages: ReadonlyMap<string, ModelLifecycleStage> = new Map(),
): Record<ReviewLane, number> {
  const counts: Record<ReviewLane, number> = {
    "no-rule-issue": 0,
    duplicate: 0,
    "possible-update": 0,
    "high-risk": 0,
    invalid: 0,
    retired: 0,
    "needs-anchor": 0,
    stale: 0,
  };
  for (const item of items) {
    counts[classifyReviewLane(item, history, now, stages)] += 1;
  }
  return counts;
}
