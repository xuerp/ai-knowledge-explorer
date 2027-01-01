import {
  Check,
  ChevronLeft,
  ChevronRight,
  ChevronUp,
  RefreshCw,
  RotateCcw,
  Search,
  X,
} from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  adminApi,
  type ReviewQueueItem,
  type FilterSuggestion,
  type FilterRun,
} from "@/services/admin-api";
import {
  reviewReasonChoices,
  reviewReasonCategoryLabels as labels,
  resolveReviewReason,
} from "@/domain/review-decision";
import type { ReviewViewModel } from "./review-view-model";

type Context = Pick<ReviewViewModel, "token" | "refresh" | "askConfirm">;
type Reason = keyof typeof reviewReasonChoices;
export function ReasonSelect({
  value,
  change,
  disabled,
  batch = false,
}: {
  value: string;
  change: (v: string) => void;
  disabled: boolean;
  batch?: boolean;
}) {
  const name = batch ? "批量拒绝原因" : "拒绝原因分类";
  return (
    <div className="min-w-0 space-y-1">
      <select
        aria-label={name}
        className="h-10 w-full rounded-md border border-input bg-background px-3 text-sm"
        value={value}
        disabled={disabled}
        onChange={(e) => change(e.target.value)}
      >
        <option value="">{name}</option>
        {(Object.keys(reviewReasonChoices) as Reason[]).map((reason) => (
          <option key={reason} value={reason}>
            {labels[reason]}
          </option>
        ))}
      </select>
      {value && (
        <p className="text-xs leading-5 text-muted-foreground">
          {reviewReasonChoices[value as Reason]}
        </p>
      )}
    </div>
  );
}

function windowLabel(dates: (string | null)[]) {
  return (dates[0] || "起始日期未知") + " 至 " + (dates[1] || "结束日期未知");
}

export function ConflictControl({
  context,
  item,
  onChange,
}: {
  context: Context;
  item: ReviewQueueItem;
  onChange?: () => Promise<void>;
}) {
  const [basis, setBasis] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [show, setShow] = useState(false);
  const name = item.disputed ? "解除冲突核验" : "转冲突核验";
  async function submit() {
    setBusy(true);
    setError("");
    try {
      await adminApi.conflict(context.token, item, basis.trim());
      setShow(false);
      setBasis("");
      await context.refresh(context.token);
      await onChange?.();
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="mt-3 min-w-0 space-y-2 text-sm [overflow-wrap:anywhere]">
      {item.disputed && <strong className="text-conflict">待冲突核验 · 暂停批准与拒绝</strong>}
      <div>
        <Button variant="outline" onClick={() => setShow(!show)}>
          {show ? <ChevronUp aria-hidden="true" /> : <Search aria-hidden="true" />}
          {show ? "收起核验" : name}
        </Button>
      </div>
      {show && (
        <div className="space-y-3 rounded-md border p-3">
          <p>原文被误读请选择“事实错误”。两份可信依据矛盾或政策可能变化时，请转冲突核验。</p>
          <div className="grid gap-3 md:grid-cols-2">
            {["本条依据", "相对依据"].map((heading, i) => {
              const claims = i ? (item.opposingClaims ?? []) : [item.claim];
              const sources = i ? (item.opposingEvidence ?? []) : item.evidenceItems;
              return (
                <section className="min-w-0 space-y-1" key={heading}>
                  <strong>{heading}</strong>
                  {!claims.length && <p>适用范围与时间未知</p>}
                  {claims.map((c) => (
                    <p key={c.id}>
                      {c.text.zh} · 对象 {c.subject || "未知"} · 适用范围见原文，未注明时未知 ·{" "}
                      {windowLabel([c.validFrom ?? null, c.validTo ?? null])}
                    </p>
                  ))}
                  {!sources.length && <p>来源缺失</p>}
                  {sources.map((e) => (
                    <div key={e.id}>
                      <a
                        className="text-signal underline"
                        href={e.url}
                        target="_blank"
                        rel="noreferrer"
                      >
                        {e.publisher} · {e.publishedAt || "发布日期未知"}
                      </a>
                      <blockquote>{e.sourceExcerpt || "原文缺失"}</blockquote>
                    </div>
                  ))}
                </section>
              );
            })}
          </div>
          <Input
            aria-label="核验依据"
            maxLength={500}
            placeholder={item.disputed ? "核验依据（至少 3 个字符）" : "争议说明（选填）"}
            value={basis}
            onChange={(e) => setBasis(e.target.value)}
          />
          <Button
            disabled={busy || Boolean(item.disputed && basis.trim().length < 3)}
            onClick={submit}
          >
            <Check aria-hidden="true" />
            确认{name}
          </Button>
          {error && (
            <p role="alert" className="text-conflict">
              {error}
            </p>
          )}
        </div>
      )}
    </div>
  );
}

type Mode = "suggestions" | "runs" | "held";
export function FilterPreview({ context, title }: { context: Context; title: string }) {
  const { token, refresh, askConfirm } = context;
  const [mode, setMode] = useState<Mode>();
  const [items, setItems] = useState<FilterSuggestion[]>([]);
  const [runs, setRuns] = useState<FilterRun[]>([]);
  const [held, setHeld] = useState<ReviewQueueItem[]>([]);
  const [offset, setOffset] = useState(0);
  const [more, setMore] = useState(false);
  const [reason, setReason] = useState("");
  const [note, setNote] = useState("");
  const [selected, setSelected] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const size = mode === "runs" ? 10 : 20;
  async function perform(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    setMessage("");
    try {
      await action();
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }
  async function load(next: Mode, start: number) {
    setSelected([]);
    setItems([]);
    setRuns([]);
    setHeld([]);
    setMore(false);
    setMode(next);
    setOffset(start);
    if (next === "suggestions") {
      const result = await adminApi.feedback(token, start);
      setItems(result.items);
      setMore(result.more);
    }
    if (next === "runs") {
      const result = await adminApi.filterRuns(token, start);
      setRuns(result.items);
      setMore(result.more);
    }
    if (next === "held") {
      const result = await adminApi.disputed(token, start);
      setHeld(result.slice(0, 20));
      setMore(result.length > 20);
    }
  }
  async function reject() {
    const chosen = items.filter((i) => selected.includes(i.id) && i.reason === reason);
    const memo = resolveReviewReason("reject", note);
    if (
      !chosen.length ||
      !(await askConfirm(
        `仅拒绝选中的 ${chosen.length} 条「${labels[reason as Reason]}」。${reviewReasonChoices[reason as Reason]} 记录保留在审核历史中。`,
        { title: "确认批量拒绝", confirmLabel: "确认拒绝", destructive: true },
      ))
    )
      return;
    const result = await adminApi.rejectSuggestions(token, chosen, memo);
    setSelected([]);
    setNote("");
    setMessage(result.map((r) => r.id + " 已拒绝").join("，"));
    await refresh(token);
    await load("suggestions", 0);
  }
  return (
    <section className="min-w-0 space-y-3 text-sm [overflow-wrap:anywhere]">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="mr-auto w-full text-xl font-semibold sm:w-auto">{title}</h2>
        {(["suggestions", "held", "runs"] as const).map((tab, i) => (
          <Button
            key={tab}
            size="sm"
            variant={mode === tab ? "default" : "outline"}
            disabled={busy}
            onClick={() => perform(() => load(tab, 0))}
          >
            {["建议拒绝", "待冲突核验", "过滤明细与复核"][i]}
          </Button>
        ))}
        {mode && (
          <Button
            variant="ghost"
            disabled={busy}
            onClick={() => {
              setMode(undefined);
              setSelected([]);
              setError("");
              setMessage("");
            }}
          >
            <ChevronUp aria-hidden="true" />
            收起
          </Button>
        )}
      </div>
      {mode && (
        <div className="space-y-3 rounded-lg border bg-muted/20 p-4">
          {mode === "suggestions" && (
            <>
              <p>
                本页建议拒绝 {items.filter((i) => i.reason).length}{" "}
                条。选定拒绝原因后，可勾选依据充分且原因相同的候选。
              </p>
              <div className="grid gap-2 sm:grid-cols-2">
                <ReasonSelect
                  batch
                  value={reason}
                  disabled={busy}
                  change={(v) => {
                    setSelected([]);
                    setReason(v);
                  }}
                />
                <Input
                  aria-label="批量备注"
                  placeholder="备注（选填）"
                  value={note}
                  maxLength={500}
                  onChange={(e) => setNote(e.target.value)}
                />
              </div>
              <details>
                <summary>待核及冲突（{items.filter((i) => !i.reason).length}）</summary>
                {items
                  .filter((i) => !i.reason)
                  .map((i) => (
                    <p
                      key={i.id}
                      className="mt-1.5 flex items-start justify-between gap-4 leading-6 sm:gap-8"
                    >
                      <span className="min-w-0">{i.text}</span>
                      <span className="max-w-[40%] shrink-0 text-right text-muted-foreground max-sm:text-xs max-sm:leading-6 sm:max-w-[35%]">
                        {i.basis}
                      </span>
                    </p>
                  ))}
              </details>
              {items
                .filter((i) => i.reason)
                .map((i) => (
                  <label className="flex items-start gap-3 border-t pt-3" key={i.id}>
                    <input
                      className="mt-1"
                      type="checkbox"
                      disabled={busy || !i.reason || i.reason !== reason}
                      checked={selected.includes(i.id)}
                      onChange={(e) =>
                        setSelected(
                          e.target.checked
                            ? [...selected, i.id]
                            : selected.filter((id) => id !== i.id),
                        )
                      }
                    />
                    <span className="min-w-0 space-y-1">
                      <strong>
                        {i.reason ? labels[i.reason] : "待核"} · {i.text}
                      </strong>
                      <span className="block">
                        {i.basis} · {i.id} · {windowLabel(i.dates)}
                      </span>
                      {i.match && (
                        <span className="block">
                          历史 {i.match} · {i.reviewedAt || "审核日期未知"} ·{" "}
                          {windowLabel(i.priorDates)}
                        </span>
                      )}
                      {i.sources.map((e, n) => (
                        <span className="block text-muted-foreground" key={n}>
                          {e.excerpt || "原文缺失"}{" "}
                          <a
                            className="text-signal underline"
                            href={e.url}
                            target="_blank"
                            rel="noreferrer"
                          >
                            查看来源
                          </a>
                        </span>
                      ))}
                    </span>
                  </label>
                ))}
              <Button
                variant="destructive"
                disabled={busy || !selected.length}
                onClick={() => perform(reject)}
              >
                <X aria-hidden="true" />
                拒绝已选（{selected.length}）
              </Button>
            </>
          )}
          {held.map((item) => (
            <article className="border-t pt-3" key={item.id}>
              {item.id} · {item.claim.text.zh}
              <ConflictControl
                context={context}
                item={item}
                onChange={() => load("held", offset)}
              />
            </article>
          ))}
          {runs.map((run) => (
            <article className="space-y-2 border-t pt-3" key={run.id}>
              <strong>
                #{run.id} · {run.sourceId} · {run.at}
              </strong>
              <p>
                快照 {run.snapshotId} · 规则 {run.rule}
              </p>
              <p>
                检查 {run.checked} 段，跳过 {run.removed} 段（{run.characters} 字符），整页免调用{" "}
                {run.avoided}，实际调用 {run.calls} 次
              </p>
              <p>
                候选 {run.total} · 命中驳回 {run.rejected} · 在审合并 {run.merged} · 已发布重复{" "}
                {run.published} · 其他排除 {run.other} · 新增待审 {run.created}
              </p>
              {run.details.map((d, n) => (
                <div key={n} className="space-y-1 rounded border p-2">
                  <p>
                    {labels[d.reason as Reason] ??
                      (d.reason === "rejected"
                        ? "命中驳回"
                        : d.reason === "retired-model"
                          ? "模型已退役"
                          : d.reason)}{" "}
                    · {d.offset < 0 ? "原文位置未知" : `字符 ${d.offset}–${d.offset + d.length}`} ·{" "}
                    {d.dates.join(" 至 ") || "原文日期未知"} {d.match && " · 匹配 " + d.match}
                  </p>
                  {d.text ? (
                    <>
                      <p>{d.text}</p>
                      <Button
                        disabled={busy}
                        variant="outline"
                        onClick={() =>
                          perform(async () => {
                            if (
                              !(await askConfirm("仅将此条送回人工审核，不自动发布。", {
                                title: "复核过滤结果",
                                confirmLabel: "送审",
                              }))
                            )
                              return;
                            const result = await adminApi.restoreFilter(token, run.id, n);
                            setMessage("审核任务 " + result.id);
                            await refresh(token);
                          })
                        }
                      >
                        <RotateCcw aria-hidden="true" />
                        重新送审
                      </Button>
                    </>
                  ) : (
                    <p>请按快照位置人工核对，不会调用模型。</p>
                  )}
                </div>
              ))}
            </article>
          ))}
          {!items.length && !held.length && !runs.length && !busy && !error && <p>本页暂无记录</p>}
          <div className="flex flex-wrap items-center gap-2">
            <Button
              variant="outline"
              disabled={!offset || busy}
              onClick={() => perform(() => load(mode, offset - size))}
            >
              <ChevronLeft aria-hidden="true" />
              上一页
            </Button>
            第 {offset / size + 1} 页
            <Button
              variant="outline"
              disabled={!more || busy}
              onClick={() => perform(() => load(mode, offset + size))}
            >
              <ChevronRight aria-hidden="true" />
              下一页
            </Button>
            <Button
              disabled={busy}
              variant="ghost"
              onClick={() => perform(() => load(mode, offset))}
            >
              <RefreshCw aria-hidden="true" />
              刷新
            </Button>
          </div>
          {busy && <p>处理中…</p>}
          {message && <p role="status">{message}</p>}
          {error && (
            <p className="text-conflict" role="alert">
              {error}
            </p>
          )}
        </div>
      )}
    </section>
  );
}
