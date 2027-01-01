import { useEffect, useState } from "react";
import { useKnowledgeSnapshot } from "@/hooks/use-knowledge";
import { adminApi } from "@/services/admin-api";
import { ChevronLeft, ChevronRight, Download, Link2, RefreshCw } from "lucide-react";

import { Button } from "@/components/ui/button";

import { QualityMetric } from "./shared";

import type { ReviewViewModel } from "./review-view-model";
export function QualityPanel({ context }: { context: ReviewViewModel }) {
  const {
    activeGoldenQuestionReport,
    goldenQuestionsBusy,
    prepareRelationGap,
    runGoldenQuestions,
    user,
    workspace,
  } = context;
  const [showEvents, setShowEvents] = useState(false);
  const ids = workspace.quality?.eventsWithMissingFactDate;
  const csv = ids?.map((id) => '"' + id.replaceAll('"', '""') + '"').join("\r\n");
  return (
    <>
      <Coverage context={context} />
      {ids ? (
        <section className="paper-card space-y-2 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="font-serif text-xl font-semibold">
              缺生效日期的事件（{ids.length} 条）
            </h2>
            {ids.length > 0 && (
              <Button asChild variant="outline" size="sm">
                <a
                  download="missing-event-date-ids.csv"
                  href={`data:text/csv;charset=utf-8,${encodeURIComponent("\uFEFFclaimId\r\n" + csv)}`}
                >
                  <Download aria-hidden="true" />
                  导出事实 ID（CSV）
                </a>
              </Button>
            )}
          </div>
          <p className="text-sm leading-6 text-muted-foreground">
            发布、下线、调价等事件既缺生效日期，引用来源也没有发布日期。请核对原文中的事件日期，无法确认时保留未知。采集日和审核日不能代替生效日。
          </p>
          {ids.length > 0 && (
            <details onToggle={(e) => setShowEvents(e.currentTarget.open)}>
              <summary className="cursor-pointer text-sm font-medium text-signal">
                查看事件与来源
              </summary>
              {showEvents && <MissingEvents ids={ids} />}
            </details>
          )}
        </section>
      ) : (
        <p className="text-sm text-muted-foreground">缺生效日期的事件清单暂不可用。</p>
      )}
      {workspace.quality && !workspace.quality.liveReady && (
        <section className="rounded-lg border border-amber-400/40 bg-amber-400/5 p-5">
          <h2 className="font-medium">正式数据验收尚未通过</h2>
          <p className="mt-1 text-sm text-muted-foreground">
            当前 {workspace.quality.entityCount} 个实体、{workspace.quality.claimCount} 条 Claim、
            {workspace.quality.relationCount}{" "}
            条关系。当前数据可用于功能与检索验证，达到关系覆盖门槛后才能切换正式数据模式。
          </p>
          {workspace.quality.evaluationScope === "overview" && (
            <div className="mt-2 flex flex-wrap items-center justify-between gap-3">
              <p className="text-xs text-muted-foreground">
                当前为快速质量概览；完整 RAG 黄金问题检索按需运行，不阻塞后台登录与刷新。
              </p>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={goldenQuestionsBusy}
                onClick={runGoldenQuestions}
              >
                <RefreshCw
                  className={`mr-2 h-3.5 w-3.5 ${goldenQuestionsBusy ? "animate-spin" : ""}`}
                />
                {goldenQuestionsBusy ? "正在运行完整评测" : "运行完整 RAG Golden"}
              </Button>
            </div>
          )}
          <div className="mt-3 grid gap-3 sm:grid-cols-2">
            <div className="rounded-md border border-border bg-background/60 p-3 text-sm">
              <div className="font-medium">Claim 审核进度</div>
              <p className="mt-1 text-xs text-muted-foreground">
                {workspace.quality.claimCount}/{workspace.quality.claimsRequired}
                ，还需审核并发布 {workspace.quality.claimsRemaining} 条。
              </p>
            </div>
            <div className="rounded-md border border-border bg-background/60 p-3 text-sm">
              <div className="font-medium">核心关系覆盖</div>
              <p className="mt-1 text-xs text-muted-foreground">
                {workspace.quality.coreEntitiesBelowFiveRelations.length} 个核心实体尚未达到 5
                条可解释关系，合计还缺 {workspace.quality.coreRelationDeficit} 条关系连接。
              </p>
            </div>
          </div>
          {activeGoldenQuestionReport && (
            <div className="mt-3 rounded-md border border-border bg-background/60 p-3 text-sm">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="font-medium">黄金问题证据可回答性</div>
                <span
                  className={`rounded-full px-2 py-1 text-xs ${
                    (activeGoldenQuestionReport.ragReady ?? activeGoldenQuestionReport.ready)
                      ? "bg-verified/10 text-verified"
                      : "bg-conflict/10 text-conflict"
                  }`}
                >
                  {activeGoldenQuestionReport.passed}/{activeGoldenQuestionReport.total} ·{" "}
                  {Math.round(activeGoldenQuestionReport.passRatio * 100)}%
                </span>
              </div>
              <p className="mt-1 text-xs text-muted-foreground">
                自动核验实体解析、带来源关系、时间证据和最短路径；正式要求 ≥{" "}
                {Math.round(activeGoldenQuestionReport.requiredRatio * 100)}%。
              </p>
              {activeGoldenQuestionReport.retrievalPassRatio !== undefined && (
                <p className="mt-1 text-xs text-muted-foreground">
                  检索通过率：
                  {Math.round(activeGoldenQuestionReport.retrievalPassRatio * 100)}% · RAG 门禁：
                  {activeGoldenQuestionReport.ragReady ? "通过" : "未通过"}
                </p>
              )}
              {activeGoldenQuestionReport.ragMetrics && (
                <div className="mt-3 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
                  {[
                    {
                      label: "实体 Recall@8",
                      value: activeGoldenQuestionReport.ragMetrics.entityRecallAt8,
                    },
                    {
                      label: "Claim Recall@8",
                      value: activeGoldenQuestionReport.ragMetrics.claimRecallAt8,
                    },
                    {
                      label: "引用覆盖",
                      value: activeGoldenQuestionReport.ragMetrics.citationCoverage,
                    },
                    {
                      label: "官方来源",
                      value: activeGoldenQuestionReport.ragMetrics.officialSourceRatio,
                    },
                    {
                      label: "时间准确",
                      value: activeGoldenQuestionReport.ragMetrics.temporalAccuracy,
                    },
                    {
                      label: "拒答准确",
                      value: activeGoldenQuestionReport.ragMetrics.refusalAccuracy,
                    },
                    {
                      label: "生命周期精度",
                      value: activeGoldenQuestionReport.ragMetrics.lifecyclePrecision,
                    },
                  ].map(({ label, value }) => (
                    <div key={label} className="rounded border border-border p-2 text-xs">
                      <div className="text-muted-foreground">{label}</div>
                      <div className="mt-1 font-medium">{Math.round(value * 100)}%</div>
                    </div>
                  ))}
                </div>
              )}
              {activeGoldenQuestionReport.results.some(
                (result) => !result.passed || result.retrievalPassed === false,
              ) && (
                <details className="mt-3">
                  <summary className="cursor-pointer text-xs font-medium">查看未通过问题</summary>
                  <div className="mt-2 space-y-2">
                    {activeGoldenQuestionReport.results
                      .filter((result) => !result.passed || result.retrievalPassed === false)
                      .map((result) => (
                        <div key={result.id} className="rounded border border-border p-2 text-xs">
                          <div className="font-medium">
                            {result.id} · {result.question}
                          </div>
                          <p className="mt-1 text-muted-foreground">{result.reason}</p>
                        </div>
                      ))}
                  </div>
                </details>
              )}
            </div>
          )}
          <ul className="mt-3 space-y-1 text-xs text-muted-foreground">
            {workspace.quality.issues.map((issue) => (
              <li key={issue}>· {issue}</li>
            ))}
          </ul>
          <div className="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
            <QualityMetric
              label="引用覆盖"
              value={workspace.quality.evidenceReferenceCoverage}
              threshold="目标 ≥ 98%"
            />
            <QualityMetric
              label="官方来源"
              value={workspace.quality.officialEvidenceRatio}
              threshold="目标 ≥ 60%"
            />
            <QualityMetric
              label="人工核验"
              value={workspace.quality.reviewedEvidenceRatio}
              threshold="目标 ≥ 90%"
            />
            <QualityMetric
              label="180 天新鲜度"
              value={workspace.quality.freshEvidenceRatio}
              threshold="目标 ≥ 80%"
            />
            <QualityMetric
              label="已核验内容"
              value={workspace.quality.verifiedContentRatio}
              threshold="目标 ≥ 80%"
            />
          </div>
          <p className="mt-3 text-xs text-muted-foreground">
            当前覆盖 {workspace.quality.evidenceDomainCount} 个来源域名，
            {workspace.quality.conflictContentCount} 条未解决冲突；正式验收要求至少 8
            个来源域名且冲突为 0。
          </p>
          {workspace.quality.coreEntitiesBelowFiveRelations.length > 0 && (
            <details className="mt-3 rounded-md border border-border bg-background/60 p-3">
              <summary className="cursor-pointer text-xs font-medium">
                查看核心实体关系缺口（{workspace.quality.coreEntitiesBelowFiveRelations.length}）
              </summary>
              <div className="mt-3 grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
                {[...workspace.quality.coreEntitiesBelowFiveRelations]
                  .sort(
                    (left, right) =>
                      (workspace.quality?.coreEntityRelationCounts[left] ?? 0) -
                        (workspace.quality?.coreEntityRelationCounts[right] ?? 0) ||
                      left.localeCompare(right),
                  )
                  .map((entityId) => {
                    const count = workspace.quality?.coreEntityRelationCounts[entityId] ?? 0;
                    const label = workspace.quality?.coreEntityRelationLabels[entityId];
                    return (
                      <div
                        key={entityId}
                        className="flex items-center justify-between gap-3 rounded border border-border px-3 py-2 text-xs"
                      >
                        <span>
                          <span className="font-medium">{label?.zh || entityId}</span>
                          <span className="ml-2 font-mono text-muted-foreground">{entityId}</span>
                        </span>
                        <div className="flex items-center gap-2">
                          <span className="text-muted-foreground">
                            当前 {count} · 还缺 {Math.max(0, 5 - count)}
                          </span>
                          {user.role === "admin" && (
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              onClick={() => prepareRelationGap(entityId)}
                            >
                              <Link2 aria-hidden="true" />
                              补关系
                            </Button>
                          )}
                        </div>
                      </div>
                    );
                  })}
              </div>
            </details>
          )}
        </section>
      )}
    </>
  );
}

const measures = [
  ["可核验事实证据覆盖率", "有有效依据的事实 / 可公开核验的事实"],
  ["已核验理由错引率", "确认错引的前提 / 抽查中可判断的前提"],
  ["首选关键理由覆盖率", "前提均有依据的理由 / 含可核验前提的理由"],
  ["必要条件判明率", "明确满足或不满足的条件 / 可核实的必要条件"],
  ["检索遗漏率", "有依据但未召回的条件 / 有依据且可回放的条件"],
  ["缺口复验通过率", "通过复验的缺口 / 已进入复验的缺口，待复验和失败未知"],
  ["有效产出与成本", "新增有效事实、解决的独立缺口、重复率、模型调用和费用均未知"],
];
function Coverage({ context }: { context: ReviewViewModel }) {
  const { token, setSection } = context;
  const [data, setData] = useState<Awaited<ReturnType<typeof adminApi.publicCoverage>>>();
  const [failed, setFailed] = useState(false);
  const [group, setGroup] = useState("");
  useEffect(() => {
    let live = true;
    setFailed(false);
    setData(undefined);
    if (token)
      adminApi
        .publicCoverage(token)
        .then((v) => {
          if (live) setData(v);
        })
        .catch(() => {
          if (live) setFailed(true);
        });
    return () => {
      live = false;
    };
  }, [token]);
  if (!data) return <p role="status">{failed ? "暂时无法读取覆盖统计" : "正在核对公开依据…"}</p>;
  const groups = [...new Set(data.rows.map((row) => row.group))];
  const active = groups.includes(group) ? group : groups[0];
  function open(label: string) {
    setSection("requests");
    window.dispatchEvent(new CustomEvent("open-knowledge-gaps", { detail: label }));
  }
  return (
    <section className="paper-card min-w-0 space-y-3 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-serif text-xl font-semibold">知识覆盖</h2>
        <select
          aria-label="对象类别"
          value={active ?? ""}
          onChange={(e) => setGroup(e.target.value)}
          className="max-w-full rounded border bg-background px-2 py-1 text-sm"
        >
          {groups.map((g) => (
            <option key={g}>{g}</option>
          ))}
        </select>
      </div>
      <p className="text-xs text-muted-foreground">
        按对象去重。缺资料、过期或冲突计入未知。选择维度查看知识缺口。
      </p>
      {active ? (
        <table className="w-full table-fixed text-right text-sm">
          <thead>
            <tr>
              <th className="w-[32%] text-left">维度</th>
              <th>已知</th>
              <th>未知</th>
              <th className="w-[31%]">明确不支持</th>
            </tr>
          </thead>
          <tbody>
            {data.rows
              .filter((r) => r.group === active)
              .map((r) => (
                <tr key={r.label} className="border-t tabular-nums">
                  <th className="text-left font-normal">
                    <button
                      type="button"
                      className="py-1.5 text-primary hover:underline"
                      onClick={() => open(r.label)}
                    >
                      {r.label}
                    </button>
                  </th>
                  <td>{r.known}</td>
                  <td>{r.unknown}</td>
                  <td>{r.negative}</td>
                </tr>
              ))}
          </tbody>
        </table>
      ) : (
        <p>暂无样本</p>
      )}
      <details className="border-t pt-3 text-sm">
        <summary className="cursor-pointer font-semibold">决策质量与审核产出</summary>
        <p className="my-2">
          当前有效公开事实 {data.facts} 条 · 审核拒绝率{" "}
          {data.reviews ? ((100 * data.rejected) / data.reviews).toFixed(1) + "%" : "暂无样本"}
          （已拒绝 {data.rejected} / 全部审核项 {data.reviews}，未知 0）
        </p>
        <p className="text-xs text-muted-foreground">
          无跨用户统计授权，未读取私人研究。以下各项授权样本量为 0，未知数无法统计。
        </p>
        {measures.map(([label, definition]) => (
          <div key={label} className="mt-2 border-t pt-2">
            <div className="flex flex-wrap justify-between gap-1">
              <span>{label}</span>
              <span>暂无样本</span>
            </div>
            <p className="text-xs text-muted-foreground">{definition}</p>
          </div>
        ))}
      </details>
      <p className="text-xs text-muted-foreground">
        统计时间 {new Date(data.at).toLocaleString()} · 公开资料与审核队列
      </p>
    </section>
  );
}

function MissingEvents({ ids }: { ids: string[] }) {
  const { data, isError } = useKnowledgeSnapshot();
  const [offset, setOffset] = useState(0);
  if (!data)
    return (
      <p className="text-sm">
        {isError ? "无法读取公开资料，可先导出事实 ID。" : "正在读取公开资料…"}
      </p>
    );
  const claims = new Map(data.claims.map((c) => [c.id, c]));
  const names = new Map(data.entities.map((e) => [e.id, e.name.zh]));
  const sources = new Map(data.evidence.map((e) => [e.id, e]));
  const start = Math.min(offset, Math.floor((ids.length - 1) / 5) * 5);
  return (
    <div className="mt-2 text-sm [overflow-wrap:anywhere]">
      <ul className="divide-y divide-border border-y">
        {ids.slice(start, start + 5).map((id) => {
          const c = claims.get(id);
          const refs =
            c?.sourceIds
              .map((key) => sources.get(key))
              .filter((e) => e && /^https?:\/\//i.test(e.url)) ?? [];
          return (
            <li key={id} className="space-y-1 py-2">
              <div className="flex flex-wrap items-baseline gap-x-3">
                <strong>{names.get(c?.entityId ?? "") || c?.subject || "未关联对象"}</strong>
                <span className="text-xs text-muted-foreground">{id}</span>
              </div>
              <p className="leading-6">
                {c?.text.zh || c?.text.en || "当前公开快照中未找到这条事实。"}
              </p>
              <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
                {refs.length
                  ? refs.map(
                      (e) =>
                        e && (
                          <a
                            className="text-signal underline"
                            href={e.url}
                            key={e.id}
                            target="_blank"
                            rel="noopener noreferrer"
                          >
                            {e.title.zh || e.publisher || e.id}
                          </a>
                        ),
                    )
                  : "暂无可打开的来源"}
              </div>
            </li>
          );
        })}
      </ul>
      {ids.length > 5 && (
        <div className="mt-2 flex flex-wrap items-center justify-end gap-2">
          <span className="mr-auto text-muted-foreground">
            {start + 1}–{Math.min(start + 5, ids.length)} / {ids.length}
          </span>
          <Button
            size="sm"
            variant="outline"
            disabled={!start}
            onClick={() => setOffset(start - 5)}
          >
            <ChevronLeft aria-hidden="true" />
            上一页
          </Button>
          <Button
            size="sm"
            variant="outline"
            disabled={start + 5 >= ids.length}
            onClick={() => setOffset(start + 5)}
          >
            <ChevronRight aria-hidden="true" />
            下一页
          </Button>
        </div>
      )}
    </div>
  );
}
