import { ClipboardPaste, Plus, Save, Scissors, Trash2 } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { adminApi } from "@/services/admin-api";
import type {
  EntryRequestView,
  VerificationPart,
  VerificationVerdict,
} from "@/services/entry-request-types";
import {
  partProblem,
  partsNote,
  splitClaim,
  verdictLabels,
  verificationClaim,
} from "@/domain/verification-parts";
import { useDraft } from "@/hooks/use-entry-request-draft";

const blank = (): VerificationPart => ({
  text: "",
  verdict: "pending",
  sourceUrl: null,
  quote: "",
  note: "",
});

/** Split a verification request into parts and judge each one. No model call. */
export function VerificationPartsEditor({
  row,
  token,
  onSaved,
  onUseNote,
}: {
  row: EntryRequestView;
  token: string;
  onSaved: (row: EntryRequestView) => void;
  onUseNote: (note: string) => void;
}) {
  // Unsaved parts survive paging and list reloads; saved parts come from the server.
  const [parts, setParts] = useDraft<VerificationPart[]>(row.id, "parts", row.verificationParts);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useDraft(row.id, "partsSaved", row.verificationParts.length > 0);
  const claim = verificationClaim(row.reason);
  function change(index: number, patch: Partial<VerificationPart>) {
    setSaved(false);
    setParts((current) => current.map((part, i) => (i === index ? { ...part, ...patch } : part)));
  }
  async function save() {
    if (busy) return;
    const problem = parts.map(partProblem).find(Boolean);
    if (problem) {
      setError(problem);
      return;
    }
    setBusy(true);
    setError("");
    try {
      const updated = await adminApi.saveVerificationParts(token, row.id, {
        version: row.version,
        parts: parts.map((part) => ({ ...part, sourceUrl: part.sourceUrl?.trim() || null })),
      });
      setSaved(true);
      onSaved(updated);
    } catch (error) {
      setError(error instanceof Error ? error.message : "保存失败，请刷新后重试。");
    } finally {
      setBusy(false);
    }
  }
  const judged = parts.length > 0 && parts.every((part) => part.verdict !== "pending");
  return (
    <section className="verification-parts" aria-label="逐项核验">
      <div className="verification-parts__head">
        <p className="text-sm font-medium">逐项核验</p>
        <p className="text-xs text-muted-foreground">
          一句话里常有几处说法，对错可能不同。拆开后每项单独判断，不调用模型。
        </p>
      </div>
      {parts.length === 0 ? (
        <div className="flex flex-wrap gap-2">
          <Button type="button" variant="outline" onClick={() => setParts(splitClaim(claim))}>
            <Scissors aria-hidden="true" />
            按标点自动拆开
          </Button>
          <Button type="button" variant="outline" onClick={() => setParts([blank()])}>
            <Plus aria-hidden="true" />
            手动添加一项
          </Button>
        </div>
      ) : (
        <ol className="verification-parts__list">
          {parts.map((part, index) => (
            <PartRow
              key={index}
              part={part}
              index={index}
              onChange={(patch) => change(index, patch)}
              onRemove={() => {
                setSaved(false);
                setParts((current) => current.filter((_, i) => i !== index));
              }}
            />
          ))}
        </ol>
      )}
      {parts.length > 0 && (
        <div className="flex flex-wrap gap-2">
          {parts.length < 8 && (
            <Button
              type="button"
              variant="outline"
              onClick={() => setParts((current) => [...current, blank()])}
            >
              <Plus aria-hidden="true" />
              添加一项
            </Button>
          )}
          {saved ? (
            <span className="verification-parts__saved" role="status">
              已保存
            </span>
          ) : (
            <Button type="button" disabled={busy} onClick={() => void save()}>
              <Save aria-hidden="true" />
              {busy ? "正在保存…" : "保存逐项判断"}
            </Button>
          )}
          {judged && saved && (
            <Button type="button" variant="outline" onClick={() => onUseNote(partsNote(parts))}>
              <ClipboardPaste aria-hidden="true" />
              把结论填入处理说明
            </Button>
          )}
        </div>
      )}
      {parts.length > 0 && !judged && (
        <p className="text-xs text-muted-foreground">每一项都判断后，才能结束这条请求。</p>
      )}
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
    </section>
  );
}

const needsSource: VerificationVerdict[] = ["stated", "inferred", "contradicted"];

function PartRow({
  part,
  index,
  onChange,
  onRemove,
}: {
  part: VerificationPart;
  index: number;
  onChange: (patch: Partial<VerificationPart>) => void;
  onRemove: () => void;
}) {
  const id = `part-${index}`;
  return (
    <li className="verification-parts__item" data-verdict={part.verdict}>
      <div className="verification-parts__row">
        <Input
          aria-label={`第 ${index + 1} 项说法`}
          value={part.text}
          maxLength={300}
          onChange={(event) => onChange({ text: event.target.value })}
        />
        <select
          aria-label={`第 ${index + 1} 项判断`}
          className="entry-request-row__entity"
          value={part.verdict}
          onChange={(event) => onChange({ verdict: event.target.value as VerificationVerdict })}
        >
          {Object.entries(verdictLabels).map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
        <Button type="button" variant="outline" onClick={onRemove} aria-label="删除这一项">
          <Trash2 aria-hidden="true" />
          删除
        </Button>
      </div>{" "}
      {needsSource.includes(part.verdict) && (
        <>
          <Input
            id={`${id}-url`}
            type="url"
            aria-label={`第 ${index + 1} 项来源地址`}
            placeholder="来源地址 https://…"
            value={part.sourceUrl ?? ""}
            maxLength={2048}
            onChange={(event) => onChange({ sourceUrl: event.target.value })}
          />
          <Textarea
            aria-label={`第 ${index + 1} 项原文摘录`}
            placeholder="原文摘录（选填），复制页面里支持这一项的那句话"
            value={part.quote}
            rows={2}
            maxLength={1000}
            onChange={(event) => onChange({ quote: event.target.value })}
          />
        </>
      )}
      {part.verdict !== "pending" && (
        <Textarea
          aria-label={`第 ${index + 1} 项说明`}
          placeholder={
            part.verdict === "inferred"
              ? "推断说明（选填），例如怎么从原文推出这一项"
              : part.verdict === "unfound"
                ? "查过的地方（选填）"
                : part.verdict === "contradicted"
                  ? "不一致的地方（选填）"
                  : "补充说明（选填）"
          }
          value={part.note}
          rows={2}
          maxLength={1000}
          onChange={(event) => onChange({ note: event.target.value })}
        />
      )}
    </li>
  );
}
