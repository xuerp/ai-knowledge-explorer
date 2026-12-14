import { canonicalPredicate, isDatedEventPredicate } from "@/domain/claim-normalization";
import type { ReviewQueueItem } from "@/services/admin-api";

export type ReviewRisk = "high" | "standard";
export type ReviewFreshness = "fresh" | "aging" | "stale" | "undated" | "standing";

export type ReviewAssessment = {
  risk: ReviewRisk;
  freshness: ReviewFreshness;
  batchSafe: boolean;
  sortScore: number;
};

/**
 * Mirrors review_item_batch_blockers in backend/app/application_rules.py. A fact
 * that dates an event or sets a price or limit needs a person even when its words
 * appear in the source: the date or the condition can still be wrong.
 */
const highRiskPredicate =
  /^(release|released|launch|announced|introduced|available)|-(on|at|date)$|deprecat|retire|shutdown|sunset|price|pricing|cost|benchmark|context|token|limit|status|availab|reject|unsupported|not-supported/;
/** Words that restrict who, when or how a fact holds; the claim may have dropped the condition. */
const restrictingWords =
  /\b(reject|rejects|rejected|no longer|not|only|except|unless|instead|cannot|can't)\b|拒绝|不再|不能|不支持|仅|只有|除了|除非|而非/i;
const months = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];

function datesIn(text: string): Set<string> {
  const found = new Set<string>();
  const pad = (value: string | number) => String(value).padStart(2, "0");
  for (const [, y, m, d] of text.matchAll(/\b(\d{4})-(\d{2})-(\d{2})\b/g))
    found.add(`${y}-${m}-${d}`);
  for (const [, month, day, year] of text.matchAll(
    /\b([a-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})\b/gi,
  )) {
    const index = months.indexOf(month.slice(0, 3).toLocaleLowerCase("en-US"));
    if (index >= 0) found.add(`${year}-${pad(index + 1)}-${pad(day)}`);
  }
  for (const [, y, m, d] of text.matchAll(/(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日/g)) {
    found.add(`${y}-${pad(m)}-${pad(d)}`);
  }
  return found;
}

/** Why one-click approval must not publish this candidate; empty when it may. */
export function batchBlockers(item: ReviewQueueItem): string[] {
  const { claim } = item;
  const reasons: string[] = [];
  if (highRiskPredicate.test(canonicalPredicate(claim.predicate)))
    reasons.push("sensitive-predicate");
  // Only an event (release, shutdown, price change) needs its own date; a standing
  // property such as a price or a limit holds as of the page it was read on.
  if (
    isDatedEventPredicate(claim.predicate) &&
    !claim.validFrom &&
    !item.evidenceItems.some((evidence) => evidence.publishedAt)
  ) {
    reasons.push("undated");
  }
  if (claim.validFrom) {
    const quoted = datesIn(
      item.evidenceItems.map((evidence) => evidence.sourceExcerpt ?? "").join(" "),
    );
    const stated = datesIn([claim.text.en, claim.text.zh].filter(Boolean).join(" "));
    stated.add(claim.validFrom);
    if (quoted.size > 0 && [...stated].some((date) => !quoted.has(date))) {
      reasons.push("date-not-in-source");
    }
  }
  if (
    [claim.text.en, claim.text.zh, claim.objectOrValue].some((text) =>
      restrictingWords.test(text ?? ""),
    )
  ) {
    reasons.push("restricting-words");
  }
  return reasons;
}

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
    batchBlockers(item).length > 0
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
    ? isDatedEventPredicate(item.claim.predicate)
      ? "undated"
      : "standing"
    : ageDays <= 90
      ? "fresh"
      : ageDays <= 365
        ? "aging"
        : "stale";
  const freshnessScore = freshness === "fresh" ? 300 : freshness === "stale" ? 0 : 100;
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
  standing: "长期属性",
};

export const reviewFreshnessHints: Record<ReviewFreshness, string> = {
  fresh: "事实生效日期在 90 天内",
  aging: "事实生效日期在 90 天到 1 年之间",
  stale: "事实生效日期超过 1 年",
  undated:
    "这是一个事件（发布、下线、调价等），但事实和来源都没写日期；采集日期不代表事件发生的时间",
  standing: "价格、规格这类长期属性不要求生效日期，以采集时的官方页面为准",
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
