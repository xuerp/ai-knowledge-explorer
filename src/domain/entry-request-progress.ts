import type {
  EntryRequestAutoState,
  EntryRequestKind,
  EntryRequestView,
} from "@/services/entry-request-types";

export const entryRequestKindLabels: Record<EntryRequestKind, string> = {
  release: "自动发现",
  verification: "常识核验",
  evidence: "资料补证",
  visitor: "收录申请",
};

export const entryRequestKindHints: Record<EntryRequestKind, string> = {
  release: "采集官方模型目录时发现的新型号",
  verification: "用户在决策结果里请求核验的“模型常识”",
  evidence: "决策助手发现候选缺少的资料",
  visitor: "访客在知识库提交的收录建议",
};

/** What the automation did, and whether a person needs to act. */
export function entryRequestProgress(row: EntryRequestView): {
  label: string;
  tone: "done" | "waiting" | "action" | "pending";
} {
  if (row.conclusion && ["resolved", "rejected"].includes(row.status))
    return { label: row.conclusion, tone: "done" };
  const verification = row.kind === "verification";
  if (row.status === "resolved")
    return { label: verification ? "核验成立" : "已收录", tone: "done" };
  if (row.status === "rejected")
    return { label: verification ? "无法核实" : "不收录", tone: "done" };
  const state: EntryRequestAutoState | null = row.autoState;
  if (state === "candidates") {
    if (row.candidatesOpen > 0) {
      return { label: `已生成事实，待审核 ${row.candidatesOpen} 条`, tone: "waiting" };
    }
    // Facts that were merged or removed from the queue cannot close the request.
    return row.candidatesApproved + row.candidatesRejected > 0
      ? { label: "事实已审核，待核对请求目标", tone: "waiting" }
      : { label: "生成的事实已不在队列里，需要人工确认", tone: "action" };
  }
  if (state === "no-evidence") return { label: "没找到新事实，需要人工确认", tone: "action" };
  if (state === "skipped") return { label: "无法自动处理，需要人工处理", tone: "action" };
  if (state === "failed") return { label: "自动处理失败，稍后重试", tone: "pending" };
  if (isBudgetWait(row)) return { label: "因模型预算暂停而等待", tone: "pending" };
  return { label: "等待自动处理", tone: "pending" };
}

/** The backend notes untried requests that wait because the model budget refuses calls. */
export function isBudgetWait(row: EntryRequestView): boolean {
  return !row.autoState && Boolean(row.autoDetail?.startsWith("因模型预算暂停而等待"));
}

/** The automation detail repeats the label for generated facts, so it is shown only otherwise. */
export function showsAutoDetail(row: EntryRequestView): boolean {
  return (
    Boolean(row.autoDetail) &&
    row.autoState !== "candidates" &&
    entryRequestProgress(row).tone !== "done"
  );
}

/** Verification requests without an official page carry an admin placeholder URL. */
export function hasOfficialPage(row: EntryRequestView): boolean {
  try {
    return new URL(row.sourceUrl).hostname !== "airadar.rainza.cn";
  } catch {
    return false;
  }
}

export function needsPerson(row: EntryRequestView): boolean {
  return entryRequestProgress(row).tone === "action";
}

/** Outcomes staff can send back for another automatic attempt, e.g. on a readable page. */
export function canRetryAutomation(row: EntryRequestView): boolean {
  return (
    (row.status === "pending" || row.status === "in-review") &&
    (row.autoState === "no-evidence" || row.autoState === "failed" || row.autoState === "skipped")
  );
}

/** One concrete next step. The long automation note stays off the status bar. */
export function entryRequestNextStep(row: EntryRequestView): string | null {
  if (!needsPerson(row)) return null;
  if (row.autoState === "skipped" && row.autoDetail?.startsWith("已核实待放行"))
    return row.autoDetail;
  if (row.context?.matches?.length) return "请核对已有对象或在途提案，确认目标后关联。";
  if (row.kind === "release") {
    return "请核对发现页原文、对象类型和所属系列。";
  }
  if (row.kind === "verification") {
    return "官方页没有能逐字核对的句子，所以没有自动驳回。展开下方用“逐项核验”拆开判断，每项选原文支持、根据原文推断、与来源不符或找不到来源。";
  }
  if (row.autoState === "skipped") {
    // The recorded reason says what to fix, e.g. a host missing from the allow-list.
    return /采集允许名单/.test(row.autoDetail ?? "")
      ? `${row.autoDetail} 加入后下一轮会自动重新处理；也可以标为不收录。`
      : `${row.autoDetail || "自动处理跳过了。"} 换一个有正文的官方页后重新处理，或标为不收录。`;
  }
  if (needsCategory(row)) {
    return "这条请求的分类不能自动建条目。展开下方，在“条目分类”里选一个分类（需要时同时改名称）后点“重新自动处理”，下一轮会建条目并抽取事实；也可以关联已有条目或标为不收录。";
  }
  return "展开下方，关联已有条目，或标为不收录。";
}

/** A visitor request whose kind (old "product", or "other") cannot add an entry by itself. */
export function needsCategory(row: Pick<EntryRequestView, "kind" | "entityType">): boolean {
  return row.kind === "visitor" && (row.entityType === "product" || row.entityType === "other");
}
