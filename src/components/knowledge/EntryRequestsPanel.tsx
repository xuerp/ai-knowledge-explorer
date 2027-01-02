import { Check, ChevronDown, Play, Plus, RefreshCw, RotateCcw, X } from "lucide-react";
import { DIRECTORIES } from "@/domain/taxonomy";
import { useCallback, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { adminApi } from "@/services/admin-api";
import type {
  EntryRequestDecision,
  EntryRequestRetry,
  EntryRequestView,
} from "@/services/entry-request-types";
import type { Entity } from "@/domain/types";
import { useEntities } from "@/hooks/use-knowledge";
import {
  canRetryAutomation,
  entryRequestKindHints,
  entryRequestKindLabels,
  entryRequestNextStep,
  entryRequestProgress,
  hasOfficialPage,
  isBudgetWait,
  needsCategory,
  needsPerson,
} from "@/domain/entry-request-progress";
import { ENTITY_CATEGORIES, requestKindLabel } from "@/domain/taxonomy";
import { visiblePageNumbers } from "@/domain/change-navigation";
import { ModelInventory } from "./ModelInventory";
import { RequestAudit } from "./RequestAudit";
import { CreateEntityForm } from "./CreateEntityForm";
import { CreateModelForm } from "./CreateModelForm";
import { VerificationPartsEditor } from "./VerificationPartsEditor";
import { clearDraft, useDraft } from "@/hooks/use-entry-request-draft";

const labels = { pending: "待审核", "in-review": "处理中", resolved: "已收录", rejected: "不收录" };
const requestFilters = {
  "open-release": "待核对新型号",
  all: "全部",
  ...entryRequestKindLabels,
  action: "人工待办",
};
const PAGE_SIZE = 5;
const OFFSET_KEY = "ai-radar-entry-requests-offset";
// Older verification requests were saved with a doubled full stop ("。。").
const tidyReason = (reason: string) => reason.replace(/([。！？.!?])\s*。/g, "$1");

export function EntryRequestsPanel({
  releaseView = 0,
  onCount,
  token,
  canCreateModels = false,
}: {
  token: string;
  releaseView?: number;
  onCount?: (value: number) => void;
  canCreateModels?: boolean;
}) {
  const [dimension, setDimension] = useState("");
  const [showGaps, setShowGaps] = useState(false);
  const [gaps, setGaps] = useState<Awaited<ReturnType<typeof adminApi.knowledgeGaps>>>([]);
  const dimensions: Record<string, string[]> = {
    价格: ["输入价", "输出价", "缓存价", "api-price"],
    上下文: ["上下文窗口", "context"],
    输入长度: ["上下文窗口", "context"],
    输入: ["input-modalities", "input-modality"],
    输出: ["output-modalities"],
    工具调用: ["tools"],
    部署: ["deployment"],
    授权: ["license"],
    接入: ["product-entry"],
  };
  const visibleGaps = dimension
    ? gaps.filter((g) => g.dimension === dimension || dimensions[dimension]?.includes(g.dimension))
    : gaps;
  const [gapState, setGapState] = useState("");
  const catalog = useEntities();
  const entities = catalog.data ?? [];
  const [rows, setRows] = useState<EntryRequestView[]>([]);
  // Kept for this tab, so reloading the browser stays on the same page of requests.
  const [offset, setOffset] = useState(() => {
    try {
      return Math.max(0, Number(window.sessionStorage.getItem(OFFSET_KEY)) || 0);
    } catch {
      return 0;
    }
  });
  useEffect(() => {
    try {
      window.sessionStorage.setItem(OFFSET_KEY, String(offset));
    } catch {
      // Storage blocked: paging still works for this visit.
    }
  }, [offset]);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    function open(event: Event) {
      setDimension(
        event instanceof CustomEvent && typeof event.detail === "string" ? event.detail : "",
      );
      setShowGaps(true);
    }
    window.addEventListener("open-knowledge-gaps", open);
    return () => window.removeEventListener("open-knowledge-gaps", open);
  }, []);
  useEffect(() => {
    if (!showGaps) return;
    let live = true;
    setGaps([]);
    setGapState("正在核对…");
    adminApi
      .knowledgeGaps(token)
      .then((data) => {
        if (live) {
          setGaps(data);
          setGapState("");
        }
      })
      .catch(() => {
        if (live) setGapState("缺口加载失败，请刷新请求。");
      });
    return () => {
      live = false;
    };
  }, [token, showGaps, refresh]);
  const [status, setStatus] = useState(() =>
    typeof window === "undefined"
      ? "all"
      : (window.sessionStorage.getItem(OFFSET_KEY + "-status") ?? "all"),
  );
  const [query, setQuery] = useState(() =>
    typeof window === "undefined"
      ? ""
      : (window.sessionStorage.getItem(OFFSET_KEY + "-query") ?? ""),
  );
  const [kind, setKind] = useState(() =>
    typeof window === "undefined"
      ? "all"
      : (window.sessionStorage.getItem(OFFSET_KEY + "-kind") ?? "all"),
  );
  useEffect(() => {
    for (const [key, value] of Object.entries({ status, query, kind }))
      window.sessionStorage.setItem(OFFSET_KEY + "-" + key, value);
  }, [status, query, kind]);
  useEffect(() => {
    if (releaseView) {
      setOffset(0);
      setKind("open-release");
      setStatus("all");
      setQuery("");
      setShowGaps(false);
      setRefresh((v) => v + 1);
    }
  }, [releaseView]);
  useEffect(() => {
    if (!onCount) return;
    let active = true;
    void adminApi
      .entryRequests(token, 0, "all", "", "open-release")
      .then((page) => {
        if (active) onCount(page.total);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [token, onCount, refresh, rows]);
  const [total, setTotal] = useState(0);
  const visible = rows.filter(
    (row) => kind === "all" || kind === "action" || kind === "open-release" || row.kind === kind,
  );
  const pageCount = Math.ceil(total / PAGE_SIZE);
  const pageIndex = Math.floor(offset / PAGE_SIZE);
  const pageNumbers = visiblePageNumbers(pageIndex, pageCount);
  useEffect(() => {
    let active = true;
    setBusy(true);
    setError("");
    adminApi
      .entryRequests(token, offset, status, query, kind)
      .then((data) => {
        if (active) {
          setRows(data.items);
          setTotal(data.total);
          // Requests closed since this page was saved: step back to the last page.
          if (!data.items.length && offset > 0)
            setOffset(Math.max(0, Math.floor((data.total - 1) / PAGE_SIZE) * PAGE_SIZE));
        }
      })
      .catch(() => {
        if (active) setError("知识维护请求暂时无法加载，请重试。");
      })
      .finally(() => {
        if (active) setBusy(false);
      });
    return () => {
      active = false;
    };
  }, [token, offset, refresh, status, query, kind]);
  const changed = useCallback(() => {
    setRefresh((value) => value + 1);
  }, []);
  // Saving part verdicts keeps the card open: replace the row without reloading the list.
  const updated = useCallback((next: EntryRequestView) => {
    setRows((current) => current.map((row) => (row.id === next.id ? next : row)));
  }, []);
  return (
    <section className="paper-card entry-requests-panel p-5" aria-labelledby="entry-requests-title">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id="entry-requests-title" className="text-lg font-semibold sm:text-xl">
          知识维护请求
        </h2>
        <div className="ml-auto flex items-center gap-2">
          <Button
            variant="outline"
            className="gap-1 px-3 aria-expanded:border-signal/30 aria-expanded:bg-signal/10 aria-expanded:text-signal"
            aria-expanded={showGaps}
            onClick={() => {
              setDimension("");
              setShowGaps(!showGaps);
            }}
          >
            知识缺口
            <ChevronDown aria-hidden="true" className={showGaps ? "rotate-180" : undefined} />
          </Button>
          <Button
            variant="outline"
            aria-label="刷新请求"
            title="刷新请求"
            className="w-9 px-0 sm:w-auto sm:px-3"
            disabled={busy}
            onClick={() => {
              void catalog.refetch();
              setRefresh((value) => value + 1);
            }}
          >
            <RefreshCw aria-hidden="true" className={busy ? "animate-spin" : undefined} />
            <span className="hidden sm:inline">刷新请求</span>
          </Button>
        </div>
      </div>
      {showGaps && (
        <section className="my-3 space-y-3 rounded-md border p-3 text-sm [overflow-wrap:anywhere]">
          <p>
            {dimension && (
              <>
                <strong>{dimension}</strong> ·{" "}
                <button
                  type="button"
                  className="text-signal underline"
                  onClick={() => setDimension("")}
                >
                  查看全部缺口
                </button>{" "}
                ·{" "}
              </>
            )}
            关联请求 {new Set(visibleGaps.flatMap((g) => g.requests)).size} 条 · 报告影响数
            暂无授权样本
          </p>
          {gapState ? (
            <p role="status">{gapState}</p>
          ) : (
            [true, false].map((confirmed) => {
              const items = visibleGaps.filter((g) => g.confirmed === confirmed);
              return (
                <div key={String(confirmed)}>
                  <h3 className="font-semibold">
                    {confirmed ? "已确认问题" : "待归类线索"}（{items.length}）
                  </h3>
                  {items.map((g) => (
                    <div
                      className="flex flex-wrap items-center gap-2 border-b py-2"
                      key={JSON.stringify([g.requests, g.dimension, g.part])}
                    >
                      <span className="min-w-0 flex-1 basis-64">
                        <strong className="font-semibold">{g.object}</strong>
                        <span className="ml-2 text-muted-foreground">
                          {g.dimension} {g.part} · {g.state}
                        </span>
                      </span>
                      {g.reviews.length > 0 && <span>审核项 {g.reviews.join("、")}</span>}
                      {g.requests.map((id) => (
                        <button
                          key={id}
                          className="text-left text-signal underline"
                          onClick={() => {
                            setKind("all");
                            setQuery(id);
                            setOffset(0);
                            setStatus("all");
                            setShowGaps(false);
                          }}
                        >
                          {g.next} · {id}
                        </button>
                      ))}
                    </div>
                  ))}
                </div>
              );
            })
          )}
        </section>
      )}
      <div
        role="group"
        aria-label="知识维护请求筛选"
        className="mt-3 grid grid-cols-3 gap-1 border-b border-border pb-1.5 sm:flex sm:flex-wrap"
      >
        {Object.entries(requestFilters).map(([value, label]) => (
          <button
            key={value}
            type="button"
            aria-pressed={kind === value}
            className="rounded-md px-1 py-2 text-sm text-muted-foreground hover:bg-muted aria-pressed:bg-signal/10 aria-pressed:font-semibold aria-pressed:text-signal sm:px-3"
            onClick={() => {
              if (kind === value) return;
              setKind(value);
              setOffset(0);
            }}
          >
            {label}
          </button>
        ))}
      </div>
      <div className="entry-requests-panel__filters">
        <Input
          aria-label="搜索知识维护请求"
          placeholder="搜索名称或请求编号"
          value={query}
          maxLength={120}
          onChange={(event) => {
            setQuery(event.target.value);
            setOffset(0);
          }}
        />
        <select
          aria-label="知识维护请求状态"
          value={status}
          onChange={(event) => {
            setStatus(event.target.value);
            setOffset(0);
          }}
        >
          <option value="all">全部状态</option>
          {Object.entries(labels).map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
      </div>
      <p className="entry-requests-panel__workflow">
        {kind === "action"
          ? "集中显示四类请求中需要人工处理的事项。"
          : "收录和发现需确认目标，常识核验需人工判断，资料补证需核对原缺口。事实在审核队列审核。"}
      </p>
      {kind === "release" && <ModelInventory token={token} />}
      <RequestAudit token={token} />
      {error && (
        <p className="mt-3 text-destructive" role="alert">
          {error}
        </p>
      )}
      {busy ? (
        <p className="mt-3" role="status">
          正在加载请求…
        </p>
      ) : error ? null : !visible.length ? (
        <p className="mt-3 text-muted-foreground">
          {query || status !== "all" || kind !== "all"
            ? "没有匹配请求，可清除搜索或切换筛选条件。"
            : "尚无知识维护请求。成功提交后会保存在这里，可刷新查看。"}
        </p>
      ) : (
        <div className="mt-4 space-y-3">
          {visible.map((row) => (
            <EntryRequestRow
              key={`${row.id}-${row.status}`}
              row={row}
              entities={entities}
              token={token}
              canCreateModels={canCreateModels}
              onChange={changed}
              onUpdate={updated}
            />
          ))}
        </div>
      )}
      {pageCount > 1 && (
        <nav className="updates-pagination" aria-label="知识维护请求分页">
          <span>
            第 {offset + 1}–{Math.min(offset + PAGE_SIZE, total)} 条，共 {total} 条
          </span>
          <div className="updates-pagination__controls">
            <button
              type="button"
              disabled={busy || pageIndex === 0}
              onClick={() => setOffset((pageIndex - 1) * PAGE_SIZE)}
            >
              上一页
            </button>
            <div className="updates-pagination__numbers">
              {pageNumbers[0] > 0 && <span aria-hidden="true">…</span>}
              {pageNumbers.map((index) => (
                <button
                  key={index}
                  type="button"
                  aria-label={`第 ${index + 1} 页`}
                  aria-current={pageIndex === index ? "page" : undefined}
                  disabled={busy}
                  onClick={() => setOffset(index * PAGE_SIZE)}
                >
                  {index + 1}
                </button>
              ))}
              {pageNumbers.at(-1)! < pageCount - 1 && <span aria-hidden="true">…</span>}
            </div>
            <button
              type="button"
              disabled={busy || pageIndex + 1 >= pageCount || Boolean(error)}
              onClick={() => setOffset((pageIndex + 1) * PAGE_SIZE)}
            >
              下一页
            </button>
          </div>
        </nav>
      )}
    </section>
  );
}

const recordLabels: Record<string, string> = {
  model: "模型",
  agent: "智能体",
  company: "组织",
  app: "应用",
  framework: "开发框架",
  tool: "工具",
  deprecated: "已弃用",
  retired: "已退役",
  active: "使用中",
  current: "当前版本",
  pending: "待审核",
  approved: "已批准",
  rejected: "已驳回",
  "needs-more-evidence": "待补证据",
  stated: "原文支持",
  inferred: "推断",
  contradicted: "与原文矛盾",
  unfound: "未找到依据",
};
function RecordField({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="grid min-w-0 grid-cols-[4.5rem_minmax(0,1fr)] gap-x-2 sm:grid-cols-[6rem_minmax(0,1fr)] sm:gap-x-3">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="min-w-0 [overflow-wrap:anywhere]">{children}</dd>
    </div>
  );
}
function EntryRequestRow({
  row,
  token,
  onChange,
  onUpdate,
  entities,
  canCreateModels,
}: {
  row: EntryRequestView;
  token: string;
  onChange: (row: EntryRequestView) => void;
  onUpdate: (row: EntryRequestView) => void;
  entities: Entity[];
  canCreateModels: boolean;
}) {
  const [creating, setCreating] = useState(false);
  // Unsent input survives paging, filtering and list reloads (kept per request id).
  const [note, setNote] = useDraft(row.id, "note", row.reviewerNote ?? "");
  const [entityId, setEntityId] = useDraft(row.id, "entityId", row.targetId ?? "");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [entityQuery, setEntityQuery] = useDraft(row.id, "entityQuery", "");
  const [retryUrl, setRetryUrl] = useDraft(row.id, "retryUrl", "");
  const [retryName, setRetryName] = useDraft(row.id, "retryName", row.name);
  const [category, setCategory] = useDraft<NonNullable<EntryRequestRetry["entityType"]> | "">(
    row.id,
    "category",
    "",
  );
  const [open, setOpen] = useDraft(row.id, "open", false);
  const linked = entities.find(
    (entity) =>
      entity.id === (["resolved", "rejected"].includes(row.status) ? row.targetId : entityId),
  );
  const choices = entities.filter(
    (entity) =>
      entity.id === entityId ||
      [entity.name.zh, entity.name.en, entity.slug, ...(entity.aliases ?? [])].some((value) =>
        value.toLowerCase().includes(entityQuery.trim().toLowerCase()),
      ),
  );
  const intake = row.kind === "visitor" || row.kind === "release";
  const [decision, setDecision] = useState("");
  const [reason, setReason] = useState("");
  async function reopen() {
    if (
      !reason.trim() ||
      !window.confirm("确认重开这条请求？原关联保留在审计中，已发布事实不会改变。")
    )
      return;
    setBusy(true);
    try {
      const result = await adminApi.reopenRequest(token, row.id, row.version, reason.trim());
      clearDraft(row.id);
      onChange(result);
    } catch (e) {
      setError(e instanceof Error ? e.message : "重开失败");
    } finally {
      setBusy(false);
    }
  }
  const closed = row.status === "resolved" || row.status === "rejected";
  const progress = entryRequestProgress(row);
  const objectName = (id?: string | null) =>
    entities.find((e) => e.id === id)?.name.zh ??
    row.context?.matches?.find((m) => m.id === id)?.name;
  const originalUrl = row.original?.sourceUrl ?? row.sourceUrl;
  const intent = row.context?.directoryIntent;
  const suggested = DIRECTORIES.find((g) => g.id === intent?.directoryId);
  const subtype = suggested?.subtypes.find((s) => s.id === intent?.subtypeId);
  const canCreate =
    canCreateModels &&
    intake &&
    (!subtype || subtype.types.length > 0) &&
    !row.context?.matches?.length &&
    !entityId;
  const discovery = row.context?.discoveredAt ?? originalUrl;
  async function decide(status: EntryRequestDecision["status"]) {
    if (busy) return;
    if (status === "resolved" && intake && !entityId.trim()) {
      setError(
        row.kind === "verification"
          ? "核验成立时，请在下方“关联已收录对象”里选上被核验的条目。"
          : "请选择已收录对象；模型可以点上方“新建模型条目”，其他类型请先在目录编辑器创建。",
      );
      return;
    }
    setBusy(true);
    setError("");
    try {
      const result = await adminApi.reviewEntryRequest(token, row.id, {
        status,
        version: row.version,
        ...(note.trim() ? { reviewerNote: note.trim() } : {}),
        ...(status === "resolved" && row.kind !== "verification"
          ? { entityId: row.kind === "evidence" ? row.context?.candidateId : entityId.trim() }
          : {}),
        ...(decision && status !== "in-review" ? { conclusion: decision } : {}),
      });
      clearDraft(row.id);
      onChange(result);
    } catch (error) {
      setError(error instanceof Error ? error.message : "更新失败，请刷新后重试。");
    } finally {
      setBusy(false);
    }
  }
  async function retry() {
    if (busy) return;
    const url = retryUrl.trim();
    if (url && !url.startsWith("https://")) {
      setError("新的来源地址必须以 https:// 开头。");
      return;
    }
    setBusy(true);
    setError("");
    try {
      const result = await adminApi.retryEntryRequest(token, row.id, {
        version: row.version,
        ...(note.trim() ? { reviewerNote: note.trim() } : {}),
        ...(url ? { sourceUrl: url } : {}),
        ...(retryName.trim() && retryName.trim() !== row.name ? { name: retryName.trim() } : {}),
        ...(category ? { entityType: category } : {}),
      });
      clearDraft(row.id, ["retryUrl", "retryName", "category"]);
      onChange(result);
    } catch (error) {
      setError(error instanceof Error ? error.message : "重新处理失败，请刷新后重试。");
    } finally {
      setBusy(false);
    }
  }
  return (
    <article className="entry-request-row min-w-0 rounded-lg border p-3 text-sm leading-6 [overflow-wrap:anywhere] sm:p-4">
      <div className="entry-request-row__header">
        <div className="flex min-w-0 max-w-full flex-wrap items-center gap-x-3 gap-y-1">
          <h3 className="min-w-0 text-base font-semibold">
            {row.name}{" "}
            <span
              className="text-sm font-normal text-muted-foreground"
              title={entryRequestKindHints[row.kind]}
            >
              · {entryRequestKindLabels[row.kind]}
            </span>
          </h3>
          <span
            className={`entry-request-row__progress entry-request-row__progress--${progress.tone}`}
          >
            {progress.label}
          </span>
        </div>
        {row.kind === "release" && (
          <p className="text-sm text-muted-foreground">
            {row.context?.vendor || "厂商待核实"} ·{" "}
            <a className="text-signal underline" href={discovery} target="_blank" rel="noreferrer">
              发现页
            </a>{" "}
            · 已创建 {Math.max(0, Math.floor((Date.now() - Date.parse(row.createdAt)) / 86400000))}{" "}
            天
          </p>
        )}
        <time className="text-sm text-muted-foreground" dateTime={row.createdAt}>
          {new Date(row.createdAt).toLocaleString("zh-CN")}
        </time>
      </div>
      <p className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-sm text-muted-foreground">
        <span>{requestKindLabel(row.entityType).zh}</span>
        <span>
          {(
            {
              visitor: "访客",
              directory: "厂商目录",
              extraction: "抽取",
              "decision-check": "决策常识",
              "decision-evidence": "决策补证",
            } as Record<string, string>
          )[row.origin ?? ""] ?? "来源待复核"}{" "}
        </span>
        <span>{row.targetId ? (objectName(row.targetId) ?? "已关联对象") : "目标待确认"}</span>
        <span>
          {row.targetId
            ? row.context?.facts?.some((f) => f.group === "目标" && f.status === "approved")
              ? "资料已更新"
              : row.context?.facts?.some(
                    (f) =>
                      f.group === "目标" && ["pending", "needs-more-evidence"].includes(f.status),
                  )
                ? "资料审核中"
                : "已建条目，待补资料"
            : closed
              ? "已结束"
              : row.kind === "verification"
                ? "逐项核验后确认"
                : row.kind === "evidence"
                  ? "核对原候选缺口"
                  : row.context?.matches?.length
                    ? "核对候选对象"
                    : "核对来源和分类"}
        </span>
      </p>
      {!closed && intake && entryRequestNextStep(row) && (
        <p className="mt-3 text-sm">{entryRequestNextStep(row)}</p>
      )}
      {!closed &&
        row.autoDetail &&
        !isBudgetWait(row) &&
        row.autoState !== "candidates" &&
        row.autoState !== "skipped" && <p className="mt-3 text-sm">{row.autoDetail}</p>}
      {!closed && isBudgetWait(row) && (
        <p className="mt-2 text-sm">
          {(row.autoDetail ?? "").replace(/^因模型预算暂停而等待：/, "")}
          预算恢复后会自动处理，不需要你操作。
        </p>
      )}
      {intent && (
        <p className="mt-4 text-sm">
          申请人建议 · {suggested?.zh ?? "不确定"} · {subtype?.zh ?? "子类型待确认"}
          {subtype && !subtype.types.length && " · 缺少兼容类型，请保留待分类"}
        </p>
      )}
      <p className="mt-2 whitespace-pre-wrap break-words">{tidyReason(row.reason)}</p>
      {hasOfficialPage(row) ? (
        <a
          href={row.sourceUrl}
          target="_blank"
          rel="noreferrer"
          className="mt-1 inline-block max-w-full text-sm text-signal underline underline-offset-4"
        >
          查看来源 · {new URL(row.sourceUrl).hostname}
        </a>
      ) : (
        <p className="mt-2 text-sm text-muted-foreground">没有官方页面链接</p>
      )}
      <details className="mt-3 border-t pt-2.5">
        <summary className="cursor-pointer font-medium">查看来源与审核记录</summary>
        <dl className="mt-2 grid gap-1.5 rounded-lg bg-muted/35 p-3 leading-5">
          <RecordField label="原始名称">{row.original?.name ?? row.name}</RecordField>
          <RecordField label="当前名称">
            {row.name} ·{" "}
            {needsCategory(row) ? "历史分类待确认" : requestKindLabel(row.entityType).zh}
          </RecordField>
          {row.original?.reason && row.original.reason !== row.reason && (
            <RecordField label="原始说明">{row.original.reason}</RecordField>
          )}
          {originalUrl && <RecordField label="提交链接">{originalUrl}</RecordField>}
          {row.kind === "release" && (
            <>
              {discovery !== originalUrl && <RecordField label="发现来源">{discovery}</RecordField>}
              <RecordField label="文档日期">{row.context?.documentDate ?? "待核对"}</RecordField>
              <RecordField label="官网">{row.context?.officialUrl ?? "待核对"}</RecordField>
              <RecordField label="所属系列">
                {objectName(row.context?.familyId) ?? "待核对"}
              </RecordField>
              <RecordField label="对象类型">
                {recordLabels[row.context?.objectType ?? ""] ?? row.context?.objectType ?? "待核对"}
              </RecordField>
              <RecordField label="原文片段">{row.context?.excerpt ?? "待核对"}</RecordField>
            </>
          )}
          {row.context?.matches?.map((m) => (
            <RecordField key={m.id} label="匹配对象">
              <div className="space-y-1">
                <p className="font-medium">
                  {m.name}
                  {m.english && m.english !== m.name && `（${m.english}）`}
                </p>
                <p className="text-muted-foreground">
                  {[
                    m.vendor,
                    objectName(m.familyId),
                    recordLabels[m.type] ?? m.type,
                    m.pending ? "待审核" : (recordLabels[m.status] ?? m.status),
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </p>
                <p>匹配依据 · {m.basis}</p>
                {!closed && !m.pending && intake && entities.some((e) => e.id === m.id) && (
                  <Button variant="outline" onClick={() => setEntityId(m.id)}>
                    <Check aria-hidden="true" />
                    选择此对象
                  </Button>
                )}
              </div>
            </RecordField>
          ))}
          {row.context?.facts?.map((f) => (
            <RecordField key={f.id} label={f.group + "事实"}>
              {objectName(f.entityId) ?? "对象待确认"} · {recordLabels[f.status] ?? f.status}
            </RecordField>
          ))}
          {row.verificationParts?.map((part, i) => (
            <RecordField key={i} label={`核验项 ${i + 1}`}>
              <p>{part.text}</p>
              <p>
                {recordLabels[part.verdict] ?? part.verdict} {part.note}
              </p>
              <p>{part.sourceUrl}</p>
            </RecordField>
          ))}
          {closed && row.autoDetail && <RecordField label="自动处理">{row.autoDetail}</RecordField>}
          <RecordField label="关联编号">
            <details>
              <summary className="cursor-pointer text-muted-foreground">查看请求和对象编号</summary>
              <div className="mt-1 space-y-1 text-xs leading-5">
                <p>
                  请求编号 · <code className="select-all">{row.id}</code>
                </p>
                {row.targetId && <p>关联目标 · {row.targetId}</p>}
                {row.context?.familyId && <p>所属系列 · {row.context.familyId}</p>}
                {row.context?.matches?.map((m) => (
                  <p key={m.id}>
                    {m.name} · {m.id} {m.familyId}
                  </p>
                ))}
                {row.context?.facts?.map((f) => (
                  <p key={f.id}>
                    {f.group}事实 · {f.id} {f.entityId}
                  </p>
                ))}
              </div>
            </details>
          </RecordField>
        </dl>
      </details>
      {closed ? (
        <>
          {(row.reviewerNote || linked) && (
            <p className="mt-4 flex flex-wrap items-center gap-x-4 gap-y-2 text-sm">
              {row.reviewerNote}
              {linked && (
                <a
                  className="text-signal underline underline-offset-4"
                  href={
                    linked.type === "model"
                      ? `/knowledge/model/${linked.slug}`
                      : `/knowledge/${linked.type}/${linked.slug}`
                  }
                >
                  查看 {linked.name.zh} 资料
                </a>
              )}
            </p>
          )}
          {intake && (
            <details className="mt-2.5 border-t pt-2.5">
              <summary className="cursor-pointer font-medium">纠正已结束请求</summary>
              <div className="mt-2 grid items-end gap-2 sm:grid-cols-[minmax(0,1fr)_auto]">
                <label className="grid gap-1 text-sm">
                  重开理由
                  <Input
                    placeholder="说明需要重新核对的内容"
                    value={reason}
                    onChange={(event) => setReason(event.target.value)}
                  />
                </label>
                <Button
                  variant="outline"
                  disabled={busy || !reason.trim()}
                  onClick={() => void reopen()}
                >
                  <RotateCcw aria-hidden="true" />
                  重开请求
                </Button>
              </div>
            </details>
          )}
        </>
      ) : (
        <details
          className="entry-request-row__review mt-3 border-t pt-2.5"
          open={open}
          onToggle={(event) => setOpen(event.currentTarget.open)}
        >
          <summary className="cursor-pointer text-sm font-medium">
            {needsPerson(row)
              ? "处理这条请求"
              : isBudgetWait(row)
                ? "手动处理（预算恢复后会自动处理）"
                : "手动处理（通常不需要）"}
          </summary>
          <fieldset disabled={busy} className="mt-2 grid min-w-0 grid-cols-1 gap-3 leading-5">
            <div className="grid min-w-0 gap-1">
              <label htmlFor={`note-${row.id}`} className="block text-sm">
                处理依据（不收录、整项核验或暂无法补齐时必填）
              </label>
              <Textarea
                id={`note-${row.id}`}
                value={note}
                onChange={(event) => setNote(event.target.value)}
                maxLength={2000}
                rows={2}
              />
            </div>
            {row.kind === "verification" && (
              <VerificationPartsEditor
                row={row}
                token={token}
                onSaved={onUpdate}
                onUseNote={setNote}
              />
            )}
            {canCreate && creating && (
              <div className="min-w-0 rounded-md border border-dashed p-3">
                {row.entityType === "model" ? (
                  <CreateModelForm
                    row={row}
                    token={token}
                    note={note}
                    onCreated={onChange}
                    onDone={() => setCreating(false)}
                  />
                ) : (
                  <CreateEntityForm
                    row={row}
                    token={token}
                    note={note}
                    onCreated={onChange}
                    onDone={() => setCreating(false)}
                  />
                )}
              </div>
            )}
            {!creating && (
              <>
                {intake && (
                  <div className="grid min-w-0 grid-cols-1 gap-1">
                    <div className="flex flex-wrap items-center justify-between gap-1">
                      <label htmlFor={`entity-${row.id}`} className="block text-sm">
                        关联已收录对象
                      </label>
                      {canCreate && (
                        <Button
                          type="button"
                          variant="link"
                          className="h-auto px-0 py-0 text-signal"
                          onClick={() => setCreating(true)}
                        >
                          <Plus aria-hidden="true" />
                          {row.entityType === "model" ? "新建模型条目" : "新建条目"}
                        </Button>
                      )}
                    </div>
                    <div className="entry-request-row__pair">
                      <Input
                        aria-label={`搜索 ${row.name} 的关联对象`}
                        value={entityQuery}
                        onChange={(event) => setEntityQuery(event.target.value)}
                        maxLength={120}
                        placeholder="按名称搜索已收录对象"
                      />
                      <select
                        id={`entity-${row.id}`}
                        className="entry-request-row__entity"
                        value={entityId}
                        onChange={(event) => setEntityId(event.target.value)}
                      >
                        <option value="">选择已收录对象</option>
                        {choices.map((entity) => (
                          <option key={entity.id} value={entity.id}>
                            {entity.name.zh} · {entity.vendor || entity.type}
                          </option>
                        ))}
                      </select>
                    </div>
                  </div>
                )}
                {intake &&
                  (canRetryAutomation(row) ||
                    row.status === "pending" ||
                    row.status === "in-review") && (
                    <div className="grid min-w-0 grid-cols-1 gap-2.5 rounded-lg bg-muted/35 p-3">
                      <div className="entry-request-row__pair">
                        <label className="grid min-w-0 gap-1 text-sm">
                          名称（按官方页原文写，自动建条目要用它）
                          <Input
                            value={retryName}
                            maxLength={120}
                            onChange={(event) => setRetryName(event.target.value)}
                          />
                        </label>
                        <label className="grid min-w-0 gap-1 text-sm">
                          {needsCategory(row)
                            ? "条目分类（这条的分类不能自动建条目，必须选一个）"
                            : `条目分类（当前：${requestKindLabel(row.entityType).zh}）`}
                          <select
                            className="entry-request-row__entity"
                            value={category}
                            onChange={(event) => setCategory(event.target.value as typeof category)}
                          >
                            <option value="">不改</option>
                            {ENTITY_CATEGORIES.map((item) => (
                              <option key={item.id} value={item.id}>
                                {item.zh}
                              </option>
                            ))}
                          </select>
                        </label>
                      </div>
                      <div className="grid min-w-0 gap-1">
                        <label htmlFor={`retry-url-${row.id}`} className="block text-sm">
                          换一个有正文的官方页（可不填，不填就用原地址）
                        </label>
                        <Input
                          id={`retry-url-${row.id}`}
                          type="url"
                          value={retryUrl}
                          onChange={(event) => setRetryUrl(event.target.value)}
                          maxLength={2048}
                          placeholder="例如 https://developers.openai.com/api/docs/models/gpt-6.1-terra.md"
                        />
                      </div>
                      <div className="flex flex-wrap items-center gap-2">
                        <p className="min-w-0 flex-[1_1_24rem] text-xs leading-5 text-muted-foreground">
                          下一轮自动处理会重新读取页面并抽取事实，占用 1
                          次每日抽取额度。事实仍要在待审核队列批准后才公开。
                        </p>
                        <Button variant="outline" onClick={() => void retry()}>
                          <RefreshCw aria-hidden="true" />
                          {busy ? "正在处理…" : "重新自动处理"}
                        </Button>
                      </div>
                    </div>
                  )}
                {row.kind === "evidence" && (
                  <p>
                    原候选 {row.context?.candidateId} ·{" "}
                    {row.context?.progress === "candidate-unavailable"
                      ? "原候选不可用"
                      : row.context?.progress === "evidence-ready"
                        ? "已补齐，待确认"
                        : "待补维度"}{" "}
                    {row.context?.dimensions?.join("、")}
                  </p>
                )}
                {(row.kind === "verification" || row.kind === "release") && (
                  <select
                    className="entry-request-row__entity"
                    aria-label="结论"
                    value={decision}
                    onChange={(e) => setDecision(e.target.value)}
                  >
                    <option value="">选择结论</option>
                    {(row.kind === "release"
                      ? ["误报", "非独立对象"]
                      : ["成立", "部分成立", "不成立", "证据不足"]
                    ).map((x) => (
                      <option key={x}>{x}</option>
                    ))}
                  </select>
                )}
                <div className="flex flex-wrap gap-2">
                  <Button variant="outline" onClick={() => void decide("in-review")}>
                    <Play aria-hidden="true" />
                    {busy ? "正在处理…" : "开始处理"}
                  </Button>
                  <Button onClick={() => void decide("resolved")}>
                    <Check aria-hidden="true" />
                    {row.kind === "verification"
                      ? "确认成立或部分成立"
                      : row.kind === "evidence"
                        ? "核对并标记已补齐"
                        : "确认关联"}
                  </Button>
                  <Button variant="outline" onClick={() => void decide("rejected")}>
                    <X aria-hidden="true" />
                    {row.kind === "verification"
                      ? "确认不成立或证据不足"
                      : row.kind === "evidence"
                        ? "暂无法补齐"
                        : "不收录"}
                  </Button>
                </div>
              </>
            )}
          </fieldset>
        </details>
      )}
      {error && (
        <p role="alert" className="mt-2 text-sm text-destructive">
          {error}
        </p>
      )}
    </article>
  );
}
