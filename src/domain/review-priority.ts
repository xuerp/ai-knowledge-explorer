import { isDatedEventPredicate } from "@/domain/claim-normalization";
import type { ReviewQueueItem } from "@/services/admin-api";

export type ReviewRisk = "high" | "standard";
export type ReviewFreshness = "fresh" | "aging" | "stale" | "undated";

export type ReviewAssessment = {
  risk: ReviewRisk;
  freshness: ReviewFreshness;
  batchSafe: boolean;
  sortScore: number;
};

const sensitivePredicates = new Set([
  "available-as",
  "availability",
  "benchmark",
  "benchmark-score",
  "benchmarked-on",
  "context-window",
  "deprecation",
  "input-price",
  "output-price",
  "price",
  "pricing",
  "released-at",
  "release-date",
  "status",
]);

export function assessReviewItem(item: ReviewQueueItem, now: Date = new Date()): ReviewAssessment {
  const subject = normalize(item.claim.subject);
  const objectOrValue = normalize(item.claim.objectOrValue);
  const anchored =
    item.status === "pending" &&
    item.conflictClaimIds.length === 0 &&
    Boolean(subject && objectOrValue) &&
    item.evidenceItems.some((evidence) => {
      const excerpt = normalize(evidence.sourceExcerpt);
      return excerpt.includes(subject) && excerpt.includes(objectOrValue);
    });
  const risk: ReviewRisk =
    item.status === "needs-more-evidence" ||
    item.conflictClaimIds.length > 0 ||
    item.evidenceItems.length === 0 ||
    item.evidenceItems.some((evidence) => evidence.type === "community") ||
    sensitivePredicates.has(normalize(item.claim.predicate))
      ? "high"
      : "standard";
  // Batch approval skips high-risk candidates, so the badge must not offer it either.
  const batchSafe = anchored && risk === "standard";
  // Age follows when the fact holds, not when it was collected: a page fetched
  // today can restate a 2024 launch. A dated event uses only its own date; a
  // standing property may fall back to the source's publication date.
  const factAt = Date.parse(item.claim.validFrom ?? "");
  const newestPublishedAt = isDatedEventPredicate(item.claim.predicate)
    ? Number.NaN
    : item.evidenceItems.reduce<number>((latest, evidence) => {
        const parsed = Date.parse(evidence.publishedAt);
        return Number.isFinite(parsed) ? Math.max(latest || 0, parsed) : latest;
      }, Number.NaN);
  const referenceAt = Number.isFinite(factAt) ? factAt : newestPublishedAt;
  const ageDays = Math.max(0, (now.getTime() - referenceAt) / 86_400_000);
  const freshness: ReviewFreshness = !Number.isFinite(referenceAt)
    ? "undated"
    : ageDays <= 90
      ? "fresh"
      : ageDays <= 365
        ? "aging"
        : "stale";
  const freshnessScore =
    freshness === "fresh" ? 300 : freshness === "aging" || freshness === "undated" ? 100 : 0;
  const riskScore = risk === "high" ? 200 : 0;
  const batchScore = batchSafe ? 25 : 0;
  const createdAt = Date.parse(item.createdAt);

  return {
    risk,
    freshness,
    batchSafe,
    sortScore:
      freshnessScore + riskScore + batchScore + (Number.isFinite(createdAt) ? createdAt / 1e13 : 0),
  };
}

export const reviewFreshnessLabels: Record<ReviewFreshness, string> = {
  fresh: "近期",
  aging: "较早",
  stale: "历史",
  undated: "缺日期",
};

export const reviewFreshnessHints: Record<ReviewFreshness, string> = {
  fresh: "事实生效日期在 90 天内",
  aging: "事实生效日期在 90 天到 1 年之间",
  stale: "事实生效日期超过 1 年",
  undated: "这条事实没有生效日期，来源也没写发布日期；采集日期不代表事实发生的时间",
};

export function orderReviewItems(
  items: readonly ReviewQueueItem[],
  now: Date = new Date(),
): ReviewQueueItem[] {
  return [...items].sort(
    (left, right) => assessReviewItem(right, now).sortScore - assessReviewItem(left, now).sortScore,
  );
}

function normalize(value: string | null | undefined): string {
  return value?.trim().toLocaleLowerCase().replace(/\s+/g, " ") ?? "";
}
