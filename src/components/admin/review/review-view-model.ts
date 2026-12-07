import { selectBatchApprovableReviewItems } from "@/domain/review-decision";
import { orderReviewItems } from "@/domain/review-priority";
import { modelLifecycleStages } from "@/domain/model-lifecycle";
import { classifyReviewLane, reviewLaneCounts } from "@/domain/review-lanes";
import {
  countSourcesByFilter,
  selectPreflightSources,
  selectRolloutSources,
  sourceMatchesFilter,
} from "@/domain/source-rollout";

import { type AdminUser } from "@/services/admin-api";

import type { Workspace } from "./types";
import type { ReviewController } from "./useReviewController";
export function buildReviewViewModel(
  controller: ReviewController,
  workspace: Workspace,
  user: AdminUser,
) {
  const { goldenQuestionReport, recentExtraction, reviewFilter, sourceFilter, sourceSearch } =
    controller;
  const allowlistedHosts = workspace.integrations?.fetchAllowedHosts ?? [];
  const activeGoldenQuestionReport = goldenQuestionReport ?? workspace.quality?.goldenQuestions;
  const sourceCounts = countSourcesByFilter(workspace.sources, allowlistedHosts);
  const filteredSources = workspace.sources.filter((source) => {
    const search = sourceSearch.trim().toLocaleLowerCase("zh-CN");
    const matchesSearch =
      !search ||
      [source.title, source.publisher, source.url, source.id].some((value) =>
        value.toLocaleLowerCase("zh-CN").includes(search),
      );
    return matchesSearch && sourceMatchesFilter(source, sourceFilter, allowlistedHosts);
  });
  const rolloutSources = selectRolloutSources(workspace.sources, allowlistedHosts);
  const rolloutTotal = selectRolloutSources(
    workspace.sources,
    allowlistedHosts,
    Number.MAX_SAFE_INTEGER,
  ).length;
  const preflightSources = selectPreflightSources(workspace.sources, allowlistedHosts);
  const pendingQueue = workspace.queue.filter(
    (item) => item.status === "pending" || item.status === "needs-more-evidence",
  );
  const reviewHistory = workspace.queue.filter(
    (item) => item.status === "approved" || item.status === "rejected",
  );
  const automationApprovals = reviewHistory.filter(
    (item) =>
      item.status === "approved" &&
      item.reviewMethod === "automation" &&
      item.evidenceItems.length > 0,
  );
  const recentCandidateIds = new Set(recentExtraction?.candidateIds ?? []);
  const lifecycleStages = modelLifecycleStages(workspace.entities);
  const laneOf = (item: (typeof pendingQueue)[number]) =>
    classifyReviewLane(item, reviewHistory, new Date(), lifecycleStages);
  const freshSafeCandidateIds = new Set(
    pendingQueue.filter((item) => laneOf(item) === "fresh-safe").map((item) => item.id),
  );
  const recentBatchApprovable = selectBatchApprovableReviewItems(
    workspace.queue,
    (recentExtraction?.candidateIds ?? []).filter((id) => freshSafeCandidateIds.has(id)),
  );
  const allBatchApprovable = selectBatchApprovableReviewItems(
    workspace.queue,
    pendingQueue.map((item) => item.id).filter((id) => freshSafeCandidateIds.has(id)),
  );
  const laneCounts = reviewLaneCounts(pendingQueue, reviewHistory, new Date(), lifecycleStages);
  const filteredPendingQueue = pendingQueue.filter((item) => {
    return reviewFilter === "all" || laneOf(item) === reviewFilter;
  });
  const orderedPendingQueue = orderReviewItems(filteredPendingQueue).sort(
    (left, right) =>
      Number(recentCandidateIds.has(right.id)) - Number(recentCandidateIds.has(left.id)),
  );
  return {
    ...controller,
    workspace,
    user,
    allowlistedHosts,
    activeGoldenQuestionReport,
    filteredSources,
    sourceCounts,
    rolloutTotal,
    preflightSources,
    rolloutSources,
    pendingQueue,
    reviewHistory,
    automationApprovals,
    recentCandidateIds,
    lifecycleStages,
    freshSafeCandidateIds,
    recentBatchApprovable,
    allBatchApprovable,
    laneCounts,
    filteredPendingQueue,
    orderedPendingQueue,
  };
}
export type ReviewViewModel = ReturnType<typeof buildReviewViewModel>;
