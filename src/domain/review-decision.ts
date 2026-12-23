export type ReviewAction = "approve" | "reject";
export const reviewReasonChoices = {
  duplicate: "同一事实不再重复入队，保留不同版本、范围和有效期。",
  outdated: "跳过已失效的同一事件，新一轮活动或新政策独立判断。",
  low_value: "跳过同一低价值陈述，其他事实照常提取。",
  unsupported_evidence: "同一依据不再送审，有新增可核实证据时重新判断。",
  fact_error: "原文不支持该解读，或数值、单位、结构有误。纠正后重新校验。",
  entity_issue: "对象不明或关联错误。目标明确或纠正后重新校验。",
};
export type ReviewReasonCategory =
  | keyof typeof reviewReasonChoices
  | "conflict"
  | "schema_error"
  | "low_confidence"
  | "entity_unresolved"
  | "retired_model";

export const reviewReasonCategoryLabels: Record<ReviewReasonCategory, string> = {
  unsupported_evidence: "证据不足",
  duplicate: "重复内容",
  conflict: "事实冲突（历史驳回）",
  outdated: "信息已过时",
  fact_error: "事实错误",
  entity_issue: "实体归属问题",
  schema_error: "结构错误",
  low_confidence: "置信度过低",
  entity_unresolved: "无法归属实体",
  low_value: "无收录价值",
  retired_model: "模型已退役",
};

type ReviewQueueState = {
  id: string;
  status: "pending" | "approved" | "rejected" | "needs-more-evidence";
  version: number;
};

type BatchReviewState = ReviewQueueState & {
  disputed?: boolean;
  claim: {
    subject?: string | null;
    objectOrValue?: string | null;
  };
  conflictClaimIds: readonly string[];
  evidenceItems: readonly { sourceExcerpt?: string | null }[];
};

const terminalReviewStatuses = new Set<ReviewQueueState["status"]>(["approved", "rejected"]);

export const defaultApprovalReason = "已人工核对事实、来源和证据。";

export function resolveReviewReason(action: "approve", input: string | undefined): string;
export function resolveReviewReason(
  action: "reject",
  input: string | undefined,
): string | undefined;
export function resolveReviewReason(
  action: ReviewAction,
  input: string | undefined,
): string | undefined;
export function resolveReviewReason(
  action: ReviewAction,
  input: string | undefined,
): string | undefined {
  const reason = input?.trim() ?? "";
  if (reason.length >= 3) return reason;
  if (action === "approve") return defaultApprovalReason;
  if (!reason) return undefined;
  throw new Error("审核备注填写后需至少 3 个字符。");
}

export function resolveReviewReasonCategory(
  action: ReviewAction,
  input: string | undefined,
): ReviewReasonCategory | undefined {
  if (action === "approve") return undefined;
  if (input && input !== "conflict" && Object.hasOwn(reviewReasonCategoryLabels, input))
    return input as ReviewReasonCategory;
  throw new Error("拒绝前请选择标准化原因分类。");
}

export function isAlreadyAppliedReviewDecision(action: ReviewAction, message: string): boolean {
  const expectedStatus = action === "approve" ? "approved" : "rejected";
  return message.toLocaleLowerCase().includes(`already ${expectedStatus}`);
}

export function mergeReviewQueue<T extends ReviewQueueState>(
  current: readonly T[],
  incoming: readonly T[],
): T[] {
  const currentById = new Map(current.map((item) => [item.id, item]));
  const incomingIds = new Set(incoming.map((item) => item.id));
  const merged = incoming.map((item) => {
    const local = currentById.get(item.id);
    if (
      local &&
      terminalReviewStatuses.has(local.status) &&
      !terminalReviewStatuses.has(item.status) &&
      local.version >= item.version
    ) {
      return local;
    }
    return item;
  });

  for (const item of current) {
    if (!incomingIds.has(item.id)) merged.push(item);
  }
  return merged;
}

export function selectBatchApprovableReviewItems<T extends BatchReviewState>(
  queue: readonly T[],
  candidateIds: readonly string[],
): T[] {
  const selectedIds = new Set(candidateIds);
  return queue.filter((item) => {
    const subject = normalizeReviewAnchor(item.claim.subject);
    const objectOrValue = normalizeReviewAnchor(item.claim.objectOrValue);
    const hasAnchoredExcerpt =
      Boolean(subject && objectOrValue) &&
      item.evidenceItems.some((evidence) => {
        const excerpt = normalizeReviewAnchor(evidence.sourceExcerpt);
        return excerpt.includes(subject) && excerpt.includes(objectOrValue);
      });

    return (
      selectedIds.has(item.id) &&
      !item.disputed &&
      item.status === "pending" &&
      item.conflictClaimIds.length === 0 &&
      hasAnchoredExcerpt
    );
  });
}

export function partitionReviewBatchItems<T>(items: readonly T[], batchSize = 50): T[][] {
  if (!Number.isInteger(batchSize) || batchSize < 1) {
    throw new Error("审核批次大小必须是正整数。");
  }
  const batches: T[][] = [];
  for (let index = 0; index < items.length; index += batchSize) {
    batches.push(items.slice(index, index + batchSize));
  }
  return batches;
}

function normalizeReviewAnchor(value: string | null | undefined): string {
  return value?.trim().toLocaleLowerCase().replace(/\s+/g, " ") ?? "";
}

/** Title for the review history fold. The page loads only the latest decisions. */
export function reviewHistoryTitle(shown: number, total: number | null | undefined): string {
  if (typeof total !== "number" || total <= shown) return `已处理审核历史（${shown}）`;
  return `已处理审核历史（共 ${total} 条，显示最近 ${shown} 条）`;
}
