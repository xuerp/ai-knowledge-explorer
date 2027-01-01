import { toast } from "sonner";

import { lifecycleIdempotencyKey, type ClaimLifecycleMatch } from "@/domain/claim-lifecycle";
import {
  isAlreadyAppliedReviewDecision,
  partitionReviewBatchItems,
  resolveReviewReasonCategory,
  resolveReviewReason,
  type ReviewAction,
  type ReviewReasonCategory,
} from "@/domain/review-decision";

import { adminApi, type ReviewQueueItem } from "@/services/admin-api";

import type { ReviewState } from "./useReviewState";
export function createReviewActions(state: ReviewState) {
  const {
    askConfirm,
    publicationReasons,
    reasonCategories,
    reasons,
    refresh,
    setBusy,
    setError,
    setPublicationReasons,
    setReasonCategories,
    setReasons,
    setReviewErrors,
    setReviewingIds,
    setWorkspace,
    token,
    workspace,
  } = state;
  const changePublicationState = async (item: ReviewQueueItem) => {
    const reason = (publicationReasons[item.id] ?? "").trim();
    if (reason.length < 3) {
      setReviewErrors((current) => ({ ...current, [item.id]: "请填写至少 3 个字的处理原因。" }));
      return;
    }
    const action = item.lifecycleStatus === "retracted" ? "restore" : "retract";
    setBusy(true);
    setReviewErrors((current) => ({ ...current, [item.id]: "" }));
    try {
      const updated = await adminApi.changePublicationState(token, item, action, reason);
      setWorkspace((current) =>
        current
          ? {
              ...current,
              queue: current.queue.map((row) => (row.id === updated.id ? updated : row)),
            }
          : current,
      );
      setPublicationReasons((current) => ({ ...current, [item.id]: "" }));
      const message =
        action === "retract" ? "事实已撤回，公开页面与检索已同步移除。" : "事实已恢复公开。";
      toast.success(message);
      await refresh(token);
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "处理失败，请刷新后重试。";
      setReviewErrors((current) => ({ ...current, [item.id]: message }));
      toast.error("处理失败", { description: message });
    } finally {
      setBusy(false);
    }
  };

  const decide = async (item: ReviewQueueItem, action: ReviewAction) => {
    let reason: string | undefined;
    let reasonCategory: ReviewReasonCategory | undefined;
    try {
      reason = resolveReviewReason(action, reasons[item.id]);
      reasonCategory = resolveReviewReasonCategory(action, reasonCategories[item.id]);
    } catch (failure) {
      const message = failure instanceof Error ? failure.message : "请填写审核理由。";
      setReviewErrors((current) => ({
        ...current,
        [item.id]: message,
      }));
      toast.error("无法提交审核", { description: message });
      return;
    }
    setReviewingIds((current) => new Set(current).add(item.id));
    setReviewErrors((current) => ({ ...current, [item.id]: "" }));
    setError("");
    try {
      const decided = await adminApi.decide(
        token,
        item.id,
        action,
        item.version,
        reason,
        reasonCategory,
      );
      setWorkspace((current) =>
        current
          ? {
              ...current,
              queue: current.queue.map((candidate) =>
                candidate.id === decided.id ? decided : candidate,
              ),
            }
          : current,
      );
      setReasons((current) => {
        const next = { ...current };
        delete next[item.id];
        return next;
      });
      setReasonCategories((current) => {
        const next = { ...current };
        delete next[item.id];
        return next;
      });
      toast.success(action === "approve" ? "批准成功" : "拒绝成功", {
        description: item.claim.text.zh,
        duration: 5_000,
      });
      try {
        await refresh(token);
      } catch {
        toast.info(
          action === "approve"
            ? "候选已批准；统计信息将在下次刷新时更新。"
            : "候选已拒绝；统计信息将在下次刷新时更新。",
        );
      }
    } catch (failure) {
      const message = failure instanceof Error ? failure.message : "审核操作失败。";
      if (isAlreadyAppliedReviewDecision(action, message)) {
        setWorkspace((current) =>
          current
            ? {
                ...current,
                queue: current.queue.map((candidate) =>
                  candidate.id === item.id
                    ? {
                        ...candidate,
                        status: action === "approve" ? "approved" : "rejected",
                        version: candidate.version + 1,
                      }
                    : candidate,
                ),
              }
            : current,
        );
        toast.success(action === "approve" ? "该候选已批准" : "该候选已拒绝", {
          description: "状态已同步，无需重复操作。",
          duration: 5_000,
        });
        void refresh(token).catch(() => undefined);
        return;
      }
      setReviewErrors((current) => ({
        ...current,
        [item.id]: message,
      }));
      toast.error("审核失败", { description: message, duration: 6_000 });
    } finally {
      setReviewingIds((current) => {
        const next = new Set(current);
        next.delete(item.id);
        return next;
      });
    }
  };

  const decideLifecycle = async (item: ReviewQueueItem, match: ClaimLifecycleMatch) => {
    const action = match.relationship === "duplicate" ? "merged-evidence" : "superseding";
    const reason =
      reasons[item.id]?.trim() ||
      (action === "merged-evidence"
        ? "确定性语义指纹一致，合并新的证据来源。"
        : "同一实体与谓词的数值、条件或有效期已修订，人工确认以新事实替代旧事实。");
    setReviewingIds((current) => new Set(current).add(item.id));
    setReviewErrors((current) => ({ ...current, [item.id]: "" }));
    try {
      const decided = await adminApi.decideLifecycle(
        token,
        item.id,
        action,
        match.target,
        item.version,
        lifecycleIdempotencyKey(item, match.target, action),
        reason,
      );
      toast.success(action === "merged-evidence" ? "证据合并成功" : "事实替代成功", {
        description:
          action === "merged-evidence"
            ? "新证据已合并到已有事实，未新增公共事实卡片。"
            : "新事实已发布，旧事实已转入可追溯历史。",
      });
      await refresh(token);
      setReasons((current) => {
        const next = { ...current };
        delete next[item.id];
        return next;
      });
      return decided;
    } catch (failure) {
      const message = failure instanceof Error ? failure.message : "事实生命周期操作失败。";
      setReviewErrors((current) => ({ ...current, [item.id]: message }));
      toast.error("无法提交生命周期操作", { description: message });
    } finally {
      setReviewingIds((current) => {
        const next = new Set(current);
        next.delete(item.id);
        return next;
      });
    }
  };

  const batchMergeDeterministicDuplicates = async () => {
    if (
      !(await askConfirm("确认把与已发布事实完全相同的候选合并为补充证据？原候选会保留在历史中。", {
        title: "合并重复候选",
        confirmLabel: "合并",
      }))
    ) {
      return;
    }
    setBusy(true);
    setError("");
    try {
      const merged = await adminApi.batchMergeDuplicates(token, 50);
      if (merged.length > 0) {
        toast.success(`已合并 ${merged.length} 条确定性重复候选；证据已归并到当前事实。`);
      } else {
        toast.info("没有找到可安全合并的确定性重复候选。");
      }
      await refresh(token);
    } catch (failure) {
      toast.error(failure instanceof Error ? failure.message : "批量合并重复候选失败。");
    } finally {
      setBusy(false);
    }
  };

  const batchRejectDeterministicallyInvalid = async () => {
    if (
      !(await askConfirm(
        "确认拒绝缺少实体或直接证据的候选？有原文、只是没逐字对上主体和取值的不会被清掉。拒绝记录会留在审核历史中。",
        { title: "清理无效候选", confirmLabel: "拒绝这些候选", destructive: true },
      ))
    ) {
      return;
    }
    setBusy(true);
    setError("");
    try {
      const rejected = await adminApi.batchRejectInvalid(token, 50);
      if (rejected.length > 0) {
        toast.success(`已拒绝 ${rejected.length} 条确定性无效候选；记录仍保留在审核历史中。`);
      } else {
        toast.info("没有找到可确定判为无效的候选，陈旧但证据完整的内容未被处理。");
      }
      await refresh(token);
    } catch (failure) {
      toast.error(failure instanceof Error ? failure.message : "批量清理无效候选失败。");
    } finally {
      setBusy(false);
    }
  };

  const batchRejectRetiredModelFacts = async (count: number) => {
    if (
      !(await askConfirm(
        `确认驳回 ${count} 条已退役模型的过时候选？弃用日期、下线日期和替代型号不会被驳回，驳回记录保留在审核历史中。`,
        { title: "驳回已退役模型的过时候选", confirmLabel: `驳回 ${count} 条`, destructive: true },
      ))
    ) {
      return;
    }
    setBusy(true);
    setError("");
    try {
      let total = 0;
      // The endpoint handles 50 per call; repeat until nothing is left.
      for (;;) {
        const rejected = await adminApi.batchRejectRetired(token, 50);
        total += rejected.length;
        if (rejected.length < 50) break;
      }
      if (total > 0) {
        toast.success(`已驳回 ${total} 条已退役模型的过时候选，原因记为「模型已退役」。`);
      } else {
        toast.info("没有找到已退役模型的过时候选。");
      }
      await refresh(token);
    } catch (failure) {
      toast.error(failure instanceof Error ? failure.message : "批量驳回已退役模型候选失败。");
    } finally {
      setBusy(false);
    }
  };

  const verifyAutomationApprovals = async () => {
    if (!workspace) return;
    const candidates = workspace.queue.filter(
      (item) =>
        item.status === "approved" &&
        item.reviewMethod === "automation" &&
        item.evidenceItems.length > 0,
    );
    if (candidates.length === 0) {
      toast.info("当前没有需要补做人工核验的自动批准项。");
      return;
    }
    setBusy(true);
    setError("");
    const decisions = new Map<string, ReviewQueueItem>();
    const failures = new Map<string, string>();
    const batches = partitionReviewBatchItems(candidates);
    const progressToastId = "review-batch-verify";
    for (const [index, batch] of batches.entries()) {
      toast.loading(
        `正在人工确认第 ${index + 1}/${batches.length} 批自动批准记录，已完成 ${decisions.size} 条。`,
        { id: progressToastId },
      );
      try {
        const verified = await adminApi.batchVerifyAutomation(
          token,
          batch.map((item) => ({
            id: item.id,
            expectedVersion: item.version,
            reason: "人工复核：已对照自动批准项的官方证据确认表述一致。",
          })),
        );
        for (const item of verified) decisions.set(item.id, item);
      } catch (failure) {
        const message = failure instanceof Error ? failure.message : "人工核验失败";
        for (const item of batch) failures.set(item.id, message);
      }
    }
    setWorkspace((current) =>
      current
        ? {
            ...current,
            queue: current.queue.map((item) => decisions.get(item.id) ?? item),
          }
        : current,
    );
    toast.dismiss(progressToastId);
    if (decisions.size > 0) {
      toast.success(`已人工确认 ${decisions.size} 条记录`, {
        description: "证据核验状态和正式数据质量指标已更新。",
        duration: 5_000,
      });
    }
    if (failures.size > 0) {
      toast.error(`${failures.size} 条自动批准记录核验失败`, {
        description: "失败批次仍保留为自动批准状态，可刷新后重试。",
        duration: 6_000,
      });
    }
    try {
      await refresh(token);
    } catch {
      toast.error("人工核验已完成，但最新工作区状态刷新失败；请稍后刷新页面。");
    } finally {
      setBusy(false);
    }
  };
  return {
    changePublicationState,
    decide,
    decideLifecycle,
    batchMergeDeterministicDuplicates,
    batchRejectDeterministicallyInvalid,
    batchRejectRetiredModelFacts,
    verifyAutomationApprovals,
  };
}
