import { useState } from "react";
import { adminApi, type ReviewQueueItem } from "@/services/admin-api";
import { ConflictControl, FilterPreview, ReasonSelect } from "./FilterPreview";
import { ReviewRevisionForm } from "@/components/knowledge/ReviewRevisionForm";
import { ArrowLeftRight, Braces, Check, Merge, RotateCcw, Trash2, Undo2, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useKnowledgeSnapshot } from "@/hooks/use-knowledge";

import { findClaimLifecycleMatches } from "@/domain/claim-lifecycle";
import { findPublishedConflicts } from "@/domain/conflict-claims";
import { modelLifecycleLabels } from "@/domain/model-lifecycle";
import {
  resolveReviewReasonCategory,
  reviewHistoryTitle,
  reviewReasonCategoryLabels,
} from "@/domain/review-decision";
import {
  assessReviewItem,
  reviewFreshnessHints,
  reviewFreshnessLabels,
} from "@/domain/review-priority";
import { type ReviewLane } from "@/domain/review-lanes";

import { reviewStatusLabel } from "./review-status";
import type { ReviewViewModel } from "./review-view-model";
export function ReviewQueuePanel({ context }: { context: ReviewViewModel }) {
  const {
    addRevision,
    allBatchApprovable,
    automationApprovals,
    batchApproveCandidates,
    batchApproveRecentCandidates,
    batchExtractCandidates,
    batchMergeDeterministicDuplicates,
    batchRejectDeterministicallyInvalid,
    batchRejectRetiredModelFacts,
    busy,
    changePublicationState,
    decide,
    decideLifecycle,
    laneCounts,
    lifecycleStages,
    orderedPendingQueue,
    pendingQueue,
    publicationReasons,
    reasonCategories,
    reasons,
    recentBatchApprovable,
    recentCandidateIds,
    recentExtraction,
    reviewErrors,
    reviewFilter,
    reviewHistory,
    reviewingIds,
    setPublicationReasons,
    setReasonCategories,
    setReasons,
    setReviewFilter,
    token,
    user,
    verifyAutomationApprovals,
    workspace,
  } = context;
  const [preview, setPreview] = useState<Awaited<
    ReturnType<typeof adminApi.duplicateCleanup>
  > | null>(null);
  const [result, setResult] = useState("");
  async function cleanup(confirm: boolean) {
    setProcessing(true);
    setResult("");
    try {
      const items =
        confirm && preview
          ? preview.map(({ id, version, claimId }) => ({ id, version, claimId }))
          : [];
      const rows = await adminApi.duplicateCleanup(token, items, confirm);
      if (!confirm) {
        setPreview(rows);
        return;
      }
      setPreview(null);
      setResult(
        "已清理 " +
          rows.filter((r) => !r.skip).length +
          " 条。" +
          rows
            .filter((r) => r.skip)
            .map((r) => r.id + " " + r.skip)
            .join("；"),
      );
      await context.refresh(token);
    } catch (e) {
      setResult(String(e));
    } finally {
      setProcessing(false);
    }
  }
  const [selected, setSelected] = useState<string[]>([]);
  const [processing, setProcessing] = useState(false);
  const [progress, setProgress] = useState("");
  const groups = new Map<string, ReviewQueueItem[]>();
  for (const item of orderedPendingQueue) {
    const excerpt = item.evidenceItems[0]?.sourceExcerpt;
    const claim = item.claim;
    const qualifiers = (claim.text.zh + " " + claim.text.en + " " + claim.objectOrValue)
      .toLowerCase()
      .match(
        /\b(?:free|basic|pro|plus|team|business|enterprise|v\d+(?:\.\d+)*)\b|(?:每|\/|per\s*)\s*(?:\d+[km]?|千|百万|次|小时)|企业版|个人版|专业版|免费版|人民币|美元/gi,
      );
    const key =
      item.snapshotId && item.entityId && excerpt
        ? JSON.stringify([
            item.snapshotId,
            item.entityId,
            claim.subject,
            excerpt,
            item.evidenceItems[0].url,
            item.evidenceItems[0].publisher,
            item.evidenceItems[0].type,
            item.evidenceItems[0].collectedAt,
            item.evidenceItems[0].title.zh,
            claim.validFrom,
            claim.validTo,
            [...new Set(qualifiers)].sort(),
          ])
        : item.id;
    const group = groups.get(key) ?? [];
    group.push(item);
    groups.set(key, group);
  }
  function selectionKey(item: ReviewQueueItem) {
    return JSON.stringify([item.id, item.version]);
  }
  function canSelect(item: ReviewQueueItem) {
    return (
      !item.disputed &&
      !item.conflictClaimIds.length &&
      item.dedupStatus !== "needs-check" &&
      !reviewingIds.has(item.id)
    );
  }
  function chosenItems(group: ReviewQueueItem[]) {
    return group.filter((item) => canSelect(item) && selected.includes(selectionKey(item)));
  }
  const reviewGroups = [...groups.values()].map((group) => ({
    group,
    count: chosenItems(group).length,
    shared: group.length > 1 ? group[0].evidenceItems[0] : undefined,
  }));
  async function submitGroup(group: ReviewQueueItem[], action: "approve" | "reject") {
    const chosen = chosenItems(group);
    const reason = reasonCategories[chosen[0]?.id];
    if (
      !chosen.length ||
      chosen.some((i) => reasonCategories[i.id] !== reason) ||
      (action === "reject" && !reason)
    ) {
      setProgress("请勾选同一原因的项，拒绝前逐项选择相同分类。");
      return;
    }
    if (
      !(await context.askConfirm(chosen.map((i) => i.claim.text.zh).join("\n"), {
        title: action === "approve" ? "按原文批准所选" : "拒绝所选",
        confirmLabel: "确认",
        destructive: action === "reject",
      }))
    )
      return;
    setProcessing(true);
    const done: string[] = [];
    let failure = "";
    try {
      for (const i of chosen) {
        await adminApi.decide(
          token,
          i.id,
          action,
          i.version,
          reasons[i.id]?.trim() || undefined,
          resolveReviewReasonCategory(action, reason),
        );
        done.push(i.id);
      }
    } catch (e) {
      failure = String(e);
    }
    const completed = new Set(chosen.slice(0, done.length).map(selectionKey));
    setSelected((ids) => ids.filter((id) => !completed.has(id)));
    setProgress(
      "已处理 " +
        (done.join("、") || "无") +
        " · 未处理 " +
        (chosen
          .slice(done.length)
          .map((i) => i.id)
          .join("、") || "无") +
        " " +
        failure,
    );
    try {
      await context.refresh(token);
    } catch {
      setProgress((v) => v + " 请刷新列表");
    } finally {
      setProcessing(false);
    }
  }
  const snapshot = useKnowledgeSnapshot().data;
  return (
    <>
      <section id="review-queue" className="scroll-mt-6 space-y-3 [overflow-wrap:anywhere]">
        <div className="space-y-2 text-sm">
          <Button
            variant="outline"
            size="sm"
            disabled={busy || processing}
            onClick={() => cleanup(false)}
          >
            <Merge />
            清理与已批准事实重复的待审项
          </Button>
          {result && <p role="status">{result}</p>}
          {preview && (
            <div className="space-y-2 rounded-md border p-3">
              <strong>清理预览（{preview.length} 条）</strong>
              {preview.map((r) => (
                <div key={r.id} className="border-t pt-2">
                  <p>待审 · {r.pending}</p>
                  <p>已批准 · {r.approved}</p>
                  <p className="text-muted-foreground">
                    {r.basis} · 新增网址 {r.urls.join("、") || "无"}
                  </p>
                </div>
              ))}
              <p>确认后将追加新证据，并将重复待审项标为已拒绝。</p>
              <div className="flex gap-2">
                <Button
                  size="sm"
                  disabled={processing || !preview.length}
                  onClick={() => cleanup(true)}
                >
                  确认清理
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  disabled={processing}
                  onClick={() => setPreview(null)}
                >
                  取消
                </Button>
              </div>
            </div>
          )}
        </div>

        <FilterPreview context={context} title="待审核队列" />
        <div className="space-y-3">
          <div>
            <p className="mt-1 text-sm text-muted-foreground">
              当前待处理 {pendingQueue.length}{" "}
              条。缺实体或缺证据才算“无效”，可以清理。有原文但没同时逐字写明主体和取值的，留在“需核对原文”。
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <select
              className="h-9 rounded-md border border-input bg-background px-3 text-sm text-foreground"
              aria-label="审核队列筛选"
              value={reviewFilter}
              onChange={(event) => setReviewFilter(event.target.value as "all" | ReviewLane)}
            >
              <option value="all">全部待审（{pendingQueue.length}）</option>
              <option value="fresh-safe">可直接批准（{laneCounts["fresh-safe"]}）</option>
              <option value="duplicate">重复（{laneCounts.duplicate}）</option>
              <option value="possible-update">可能是更新（{laneCounts["possible-update"]}）</option>
              <option value="high-risk">需逐条核对（{laneCounts["high-risk"]}）</option>
              <option value="invalid">无效（{laneCounts.invalid}）</option>
              <option value="retired">已退役模型（{laneCounts.retired}）</option>
              <option value="needs-anchor">需核对原文（{laneCounts["needs-anchor"]}）</option>
              <option value="stale">信息过旧（{laneCounts.stale}）</option>
            </select>
            {/* Only actions with work to do are shown, so the row stays short. */}
            {allBatchApprovable.length > 0 && (
              <Button
                type="button"
                disabled={busy}
                onClick={() => batchApproveCandidates(pendingQueue.map((item) => item.id))}
                title="批准新鲜安全候选：证据完整、无冲突且不重复"
              >
                <Check />
                一键批准（{allBatchApprovable.length}）
              </Button>
            )}
            {laneCounts.duplicate > 0 && (
              <Button
                type="button"
                variant="outline"
                disabled={busy}
                onClick={batchMergeDeterministicDuplicates}
              >
                <Merge aria-hidden="true" />
                合并重复（{laneCounts.duplicate}）
              </Button>
            )}
            {laneCounts.invalid > 0 && (
              <Button
                type="button"
                variant="outline"
                disabled={busy}
                onClick={batchRejectDeterministicallyInvalid}
              >
                <Trash2 aria-hidden="true" />
                清理无效（{laneCounts.invalid}）
              </Button>
            )}
            {laneCounts.retired > 0 && (
              <Button
                type="button"
                variant="outline"
                disabled={busy}
                onClick={() => batchRejectRetiredModelFacts(laneCounts.retired)}
                title="只驳回已退役模型的规格、价格等事实；弃用日期、下线日期和替代型号保留"
              >
                <X aria-hidden="true" />
                驳回已退役模型的过时候选（{laneCounts.retired}）
              </Button>
            )}
            {user.role === "admin" && workspace.extractionPlan.length > 0 && (
              <Button
                type="button"
                variant="ghost"
                disabled={busy}
                onClick={batchExtractCandidates}
                className="ml-auto"
              >
                <Braces />
                立即抽取（{Math.min(10, workspace.extractionPlan.length)} 个页面）
              </Button>
            )}
          </div>
        </div>
        {workspace.extractionPlan
          .filter((x) => x.continuation)
          .map((x) => (
            <p key={x.snapshotId}>
              {x.sourceTitle} · {x.continuation}
            </p>
          ))}
        {pendingQueue.length === 0 && (
          <div className="paper-card p-5 text-sm text-muted-foreground">当前没有待审核候选。</div>
        )}
        {pendingQueue.length > 0 && orderedPendingQueue.length === 0 && (
          <div className="paper-card p-5 text-sm text-muted-foreground">
            当前筛选条件下没有候选；切换为“全部待审”可查看完整开放队列。
          </div>
        )}
        {recentExtraction && recentExtraction.candidateIds.length > 0 && (
          <div className="rounded-lg border border-signal/30 bg-signal/5 p-4 text-sm">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <div className="font-medium">本次抽取：{recentExtraction.sourceTitle}</div>
                <p className="mt-1 text-xs text-muted-foreground">
                  {`蓝色边框标记的是刚生成的 ${recentExtraction.candidateIds.length} 条候选；批量批准只处理具备可定位原文锚点且无冲突的待审项，其余条目会自动保留。`}
                </p>
              </div>
              <Button
                type="button"
                size="sm"
                disabled={busy || recentBatchApprovable.length === 0}
                onClick={batchApproveRecentCandidates}
              >
                <Check />
                批准本批安全候选（{recentBatchApprovable.length}）
              </Button>
            </div>
          </div>
        )}
        {progress && <p role="status">{progress}</p>}
        {reviewGroups.map(({ group, count, shared }) => (
          <div key={group[0].id} className="min-w-0 space-y-2">
            {shared && (
              <div className="space-y-2 rounded-md border bg-muted/30 px-3 py-2.5 text-sm [overflow-wrap:anywhere]">
                <div className="flex flex-wrap items-baseline gap-x-3">
                  <strong>同一段原文提取了 {group.length} 条事实</strong>
                  <span className="text-xs text-muted-foreground">
                    可逐条审核，也可勾选多条一起处理
                  </span>
                </div>
                <blockquote className="border-l-2 border-signal/40 pl-3 leading-6">
                  {shared.sourceExcerpt}
                </blockquote>
                <div className="flex flex-wrap items-baseline gap-x-2 text-xs text-muted-foreground">
                  <a
                    href={shared.url}
                    className="text-signal underline underline-offset-4"
                    target="_blank"
                    rel="noreferrer"
                  >
                    {shared.title.zh} ↗
                  </a>
                  <span>
                    {shared.publisher} · {shared.type} · 采集于 {shared.collectedAt}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-2 border-t pt-2">
                  <span role="status" className="mr-auto text-muted-foreground">
                    已选 {count} / {group.length}
                  </span>
                  <Button
                    disabled={processing || !count}
                    size="sm"
                    onClick={() => submitGroup(group, "approve")}
                  >
                    <Check aria-hidden="true" />
                    批准已选
                  </Button>
                  <Button
                    disabled={processing || !count}
                    variant="outline"
                    size="sm"
                    onClick={() => submitGroup(group, "reject")}
                  >
                    <X aria-hidden="true" />
                    拒绝已选
                  </Button>
                </div>
              </div>
            )}
            {group.map((item) => {
              const reviewing = processing || reviewingIds.has(item.id) || Boolean(item.disputed);
              const evidenceItems = shared ? item.evidenceItems.slice(1) : item.evidenceItems;
              const assessment = assessReviewItem(item);
              const lifecycleMatches = findClaimLifecycleMatches(item, reviewHistory);
              const modelStage = item.entityId ? lifecycleStages.get(item.entityId) : undefined;
              return (
                <article
                  key={item.id}
                  className={`paper-card min-w-0 p-4 [overflow-wrap:anywhere] ${recentCandidateIds.has(item.id) ? "border-signal/50 ring-1 ring-signal/20" : ""}`}
                >
                  <div className="flex flex-wrap justify-between gap-3">
                    <div>
                      {item.dedupStatus === "needs-check" && (
                        <p className="mb-1 text-sm text-conflict">
                          与已有记录相似，请单独核对日期、条件或新增来源 · {item.relatedClaimId}
                        </p>
                      )}
                      <div className="flex items-start gap-2">
                        {shared && canSelect(item) && (
                          <input
                            className="mt-1 size-4 shrink-0 cursor-pointer accent-signal"
                            type="checkbox"
                            aria-label={"选择事实：" + item.claim.text.zh}
                            disabled={processing}
                            checked={selected.includes(selectionKey(item))}
                            onChange={(e) =>
                              setSelected(
                                e.target.checked
                                  ? [...selected, selectionKey(item)]
                                  : selected.filter((key) => key !== selectionKey(item)),
                              )
                            }
                          />
                        )}
                        <h3 className="min-w-0 font-medium [overflow-wrap:anywhere]">
                          {item.claim.text.zh}
                        </h3>
                      </div>
                      <div className="mt-1 font-mono text-xs text-muted-foreground">{item.id}</div>
                      <p className="mt-1 text-sm text-muted-foreground">{item.claim.text.en}</p>
                    </div>
                    <div className="flex flex-wrap justify-end gap-1.5">
                      {/* Every card here is pending, so only a status that differs is shown. */}
                      {(recentCandidateIds.has(item.id) || item.status !== "pending") && (
                        <span className="h-fit rounded-full border border-border px-2.5 py-1 text-xs">
                          {recentCandidateIds.has(item.id)
                            ? "本次抽取"
                            : reviewStatusLabel(item.status)}
                        </span>
                      )}
                      {item.conflictClaimIds.length > 0 && (
                        <span className="h-fit rounded-full bg-conflict/10 px-2.5 py-1 text-xs text-conflict">
                          与已发布不一致
                        </span>
                      )}
                      <span
                        className={`h-fit rounded-full px-2.5 py-1 text-xs ${
                          assessment.freshness === "undated"
                            ? "bg-unverified/10 text-unverified"
                            : "bg-signal/10 text-signal"
                        }`}
                        title={reviewFreshnessHints[assessment.freshness]}
                      >
                        {reviewFreshnessLabels[assessment.freshness]}
                      </span>
                      {modelStage && (
                        <span
                          className={`h-fit rounded-full px-2.5 py-1 text-xs ${
                            modelStage === "retired"
                              ? "bg-muted text-muted-foreground"
                              : "bg-unverified/10 text-unverified"
                          }`}
                        >
                          {modelLifecycleLabels[modelStage]}
                        </span>
                      )}
                      {assessment.batchSafe && (
                        <span className="h-fit rounded-full bg-verified/10 px-2.5 py-1 text-xs text-verified">
                          可直接批准
                        </span>
                      )}
                    </div>
                  </div>
                  {(item.conflictClaimIds.length > 0 || item.reasonNote || item.reviewReason) && (
                    <div className="mt-3 rounded-md border border-conflict/30 bg-conflict/10 p-3 text-sm">
                      {item.reasonNote ?? item.reviewReason}
                      {item.conflictClaimIds.length > 0 && (
                        <div className="mt-1 text-xs text-muted-foreground">
                          冲突事实编号：
                          <span className="font-mono">{item.conflictClaimIds.join(", ")}</span>
                        </div>
                      )}
                      {findPublishedConflicts(item.conflictClaimIds, snapshot).map((conflict) => (
                        <div
                          key={conflict.id}
                          className="mt-2 rounded-md border border-border bg-background p-3 text-foreground"
                        >
                          <div className="text-xs font-medium text-muted-foreground">
                            已发布事实 <span className="font-mono">{conflict.id}</span>
                          </div>
                          {conflict.claim ? (
                            <>
                              <p className="mt-1">{conflict.claim.text.zh}</p>
                              <p className="mt-1 text-xs text-muted-foreground">
                                生效日期：{conflict.claim.validFrom ?? "未记录"}
                              </p>
                              {conflict.evidence.map((source) => (
                                <div key={source.id} className="mt-2 text-xs">
                                  {source.sourceExcerpt && (
                                    <blockquote className="border-l-2 border-signal/40 pl-3 leading-relaxed text-muted-foreground">
                                      {source.sourceExcerpt}
                                    </blockquote>
                                  )}
                                  <a
                                    className="mt-1 inline-block text-signal underline underline-offset-4"
                                    href={source.url}
                                    target="_blank"
                                    rel="noreferrer"
                                  >
                                    打开原文
                                  </a>
                                </div>
                              ))}
                            </>
                          ) : (
                            <p className="mt-1 text-xs text-muted-foreground">
                              当前公开数据里找不到这条事实，可能已被撤回。
                            </p>
                          )}
                        </div>
                      ))}
                    </div>
                  )}
                  {(!shared || evidenceItems.length > 0) && (
                    <div className="mt-4 space-y-2 rounded-md border border-border bg-muted/20 p-3">
                      <div className="text-xs font-medium text-muted-foreground">
                        {shared ? "补充依据" : "核验依据"}（{evidenceItems.length}）
                      </div>
                      {evidenceItems.length === 0 ? (
                        <p className="text-sm text-conflict">
                          当前候选缺少可查看的证据，不能批准。
                        </p>
                      ) : (
                        evidenceItems.map((evidence) => (
                          <div
                            key={evidence.id}
                            className="flex flex-col gap-1 border-t border-border pt-2 first:border-0 first:pt-0 sm:flex-row sm:items-start sm:justify-between"
                          >
                            <div className="min-w-0">
                              <div className="text-sm font-medium">{evidence.title.zh}</div>
                              <div className="text-xs text-muted-foreground">
                                {evidence.publisher} · {evidence.type} · 采集于{" "}
                                {evidence.collectedAt}
                              </div>
                              {evidence.sourceExcerpt &&
                                evidence.sourceExcerpt !== shared?.sourceExcerpt && (
                                  <blockquote className="mt-2 border-l-2 border-signal/40 pl-3 text-xs leading-relaxed text-muted-foreground">
                                    {evidence.sourceExcerpt}
                                  </blockquote>
                                )}
                            </div>
                            <a
                              className="shrink-0 text-sm text-signal underline underline-offset-4"
                              href={evidence.url}
                              target="_blank"
                              rel="noreferrer"
                            >
                              打开原文
                            </a>
                          </div>
                        ))
                      )}
                    </div>
                  )}{" "}
                  {lifecycleMatches.length > 0 && (
                    <div className="mt-4 rounded-md border border-signal/30 bg-signal/5 p-3">
                      <div className="text-sm font-medium">可能关联的已发布事实</div>
                      <p className="mt-1 text-xs text-muted-foreground">
                        系统只按实体、谓词、标准化值和有效期做确定性提示，最终动作仍由审核员确认。
                      </p>
                      <div className="mt-3 space-y-2">
                        {lifecycleMatches.map((match) => (
                          <div
                            key={match.target.id}
                            className="flex flex-col gap-2 rounded-md border border-border bg-background/70 p-3 sm:flex-row sm:items-center sm:justify-between"
                          >
                            <div className="min-w-0">
                              <div className="text-sm">{match.target.claim.text.zh}</div>
                              <div className="mt-1 text-xs text-muted-foreground">
                                {match.relationship === "duplicate" ? "完全重复" : "可能更新"} ·
                                目标 {match.target.claim.id} · {match.target.evidenceItems.length}{" "}
                                条证据
                              </div>
                            </div>
                            <Button
                              type="button"
                              size="sm"
                              variant={match.relationship === "duplicate" ? "outline" : "default"}
                              disabled={reviewing}
                              onClick={() => decideLifecycle(item, match)}
                            >
                              {match.relationship === "duplicate" ? (
                                <Merge aria-hidden="true" />
                              ) : (
                                <ArrowLeftRight aria-hidden="true" />
                              )}
                              {match.relationship === "duplicate" ? "合并证据" : "替代此事实"}
                            </Button>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                  <div className="mt-2 grid gap-2 lg:grid-cols-[minmax(10rem,0.7fr)_minmax(16rem,1.5fr)_auto_auto]">
                    <ReasonSelect
                      value={reasonCategories[item.id] ?? ""}
                      disabled={reviewing}
                      change={(v) =>
                        setReasonCategories((current) => ({ ...current, [item.id]: v }))
                      }
                    />
                    <Input
                      aria-label="审核备注"
                      maxLength={500}
                      placeholder="审核备注（可选）"
                      value={reasons[item.id] ?? ""}
                      disabled={reviewing}
                      onChange={(event) =>
                        setReasons((current) => ({ ...current, [item.id]: event.target.value }))
                      }
                    />
                    <Button
                      onClick={() => decide(item, "approve")}
                      disabled={reviewing || item.evidenceItems.length === 0}
                    >
                      <Check />
                      {item.disputed ? "待核验" : reviewing ? "处理中…" : "批准"}
                    </Button>
                    <Button
                      variant="destructive"
                      onClick={() => decide(item, "reject")}
                      disabled={reviewing}
                    >
                      <X />
                      拒绝
                    </Button>
                  </div>
                  <ConflictControl item={item} context={context} />
                  {reviewErrors[item.id] && (
                    <p className="mt-2 text-sm text-conflict" role="alert">
                      {reviewErrors[item.id]}
                    </p>
                  )}
                  <ReviewRevisionForm item={item} token={token} onCreated={addRevision} />
                </article>
              );
            })}
          </div>
        ))}
      </section>
      {automationApprovals.length > 0 && (
        <section className="rounded-lg border border-amber-400/40 bg-amber-400/5 p-5">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div>
              <h2 className="font-serif text-xl font-semibold">自动批准项待人工确认</h2>
              <p className="mt-1 text-sm text-muted-foreground">
                这些关系已通过严格原文锚定并公开，但不会冒充人工核验。请对照下方原文后批量确认；
                单次最多处理 50 条。
              </p>
            </div>
            <Button type="button" disabled={busy} onClick={verifyAutomationApprovals}>
              <Check />
              人工确认本批（{Math.min(50, automationApprovals.length)}）
            </Button>
          </div>
          <div className="mt-4 max-h-96 space-y-3 overflow-y-auto pr-1">
            {automationApprovals.slice(0, 50).map((item) => (
              <article
                key={item.id}
                className="rounded-md border border-border bg-background/70 p-3"
              >
                <p className="text-sm font-medium">{item.claim.text.zh}</p>
                <div className="mt-2 space-y-2">
                  {item.evidenceItems.map((evidence) => (
                    <div key={evidence.id} className="text-xs text-muted-foreground">
                      {evidence.sourceExcerpt && (
                        <blockquote className="border-l-2 border-signal/40 pl-3 leading-relaxed">
                          {evidence.sourceExcerpt}
                        </blockquote>
                      )}
                      <a
                        className="mt-1 inline-block text-signal underline underline-offset-4"
                        href={evidence.url}
                        target="_blank"
                        rel="noreferrer"
                      >
                        打开官方原文
                      </a>
                    </div>
                  ))}
                </div>
              </article>
            ))}
          </div>
        </section>
      )}
      {reviewHistory.length > 0 && (
        <details className="paper-card p-5">
          <summary className="cursor-pointer font-serif text-xl font-semibold">
            {reviewHistoryTitle(reviewHistory.length, workspace.reviewInventory?.decidedTotal)}
          </summary>
          <div className="mt-4 divide-y divide-border">
            {reviewHistory.map((item) => (
              <article key={item.id} className="py-4 first:pt-0 last:pb-0">
                <div className="flex flex-col items-start gap-3 sm:flex-row sm:justify-between">
                  <div className="w-full min-w-0 flex-1 sm:w-auto">
                    <div className="break-all font-mono text-xs text-muted-foreground">
                      {item.id}
                    </div>
                    <p className="mt-2 text-sm font-medium">{item.claim.text.zh}</p>
                    {(item.status === "rejected" || item.reasonNote || item.reviewReason) && (
                      <p className="mt-1 text-xs text-muted-foreground">
                        {item.reasonCategory
                          ? `${reviewReasonCategoryLabels[item.reasonCategory]} · `
                          : item.status === "rejected"
                            ? "历史未分类 · "
                            : ""}
                        {item.reasonNote ?? item.reviewReason}
                      </p>
                    )}
                  </div>
                  <span className="whitespace-nowrap rounded-full border border-border px-2.5 py-1 text-xs">
                    {item.lifecycleStatus === "retracted"
                      ? "已撤回"
                      : item.status === "approved"
                        ? item.lifecycleStatus === "superseded"
                          ? "已替代"
                          : item.lifecycleStatus === "historical"
                            ? item.publicationAction === "merged-evidence"
                              ? "已并入证据"
                              : "历史记录"
                            : "已批准 · 当前公开"
                        : "已拒绝"}
                    {item.reviewMethod === "automation"
                      ? " · 自动批准"
                      : item.reviewMethod === "human"
                        ? " · 人工审核"
                        : " · 历史记录"}
                  </span>
                </div>
                <ReviewRevisionForm item={item} token={token} onCreated={addRevision} />
                {item.status === "approved" &&
                  item.publicationAction !== "merged-evidence" &&
                  (item.lifecycleStatus === "current" || item.lifecycleStatus === "retracted") && (
                    <details className="mt-3">
                      <summary className="cursor-pointer text-sm text-muted-foreground">
                        {item.lifecycleStatus === "retracted" ? "恢复公开" : "撤回公开事实"}
                      </summary>
                      <p className="mt-2 text-xs text-muted-foreground">
                        {item.lifecycleStatus === "retracted"
                          ? "复核原文与事实后可以恢复公开；此次处理也会保留在审计中。"
                          : "撤回后从公开页面、图谱与检索移除，来源和审核历史保留。"}
                      </p>
                      <form
                        className="mt-2 flex flex-wrap items-start gap-2"
                        onSubmit={(event) => {
                          event.preventDefault();
                          void changePublicationState(item);
                        }}
                      >
                        <Input
                          className="min-w-0 flex-1 basis-64"
                          aria-label={`${item.lifecycleStatus === "retracted" ? "恢复" : "撤回"}原因 ${item.id}`}
                          placeholder="处理原因（必填）"
                          required
                          minLength={3}
                          maxLength={500}
                          value={publicationReasons[item.id] ?? ""}
                          onChange={(event) =>
                            setPublicationReasons((current) => ({
                              ...current,
                              [item.id]: event.target.value,
                            }))
                          }
                        />
                        <Button
                          type="submit"
                          size="sm"
                          variant="outline"
                          className="whitespace-nowrap"
                          disabled={busy}
                        >
                          {item.lifecycleStatus === "retracted" ? (
                            <RotateCcw aria-hidden="true" />
                          ) : (
                            <Undo2 aria-hidden="true" />
                          )}
                          {item.lifecycleStatus === "retracted" ? "恢复公开" : "撤回公开"}
                        </Button>
                      </form>
                      {reviewErrors[item.id] && (
                        <p role="alert" className="mt-2 text-xs text-destructive">
                          {reviewErrors[item.id]}
                        </p>
                      )}
                    </details>
                  )}
              </article>
            ))}
          </div>
        </details>
      )}
    </>
  );
}
