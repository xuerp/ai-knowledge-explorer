import { useRef, useState, type FormEvent } from "react";
import { CheckCircle2, Loader2 } from "lucide-react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useApp } from "@/lib/app-state";
import { userApi } from "@/services/user-api";
import type { EntryRequestPayload, EntryRequestReceipt } from "@/services/entry-request-types";

export function EntryRequestDialog() {
  const { t } = useApp();
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [entityType, setEntityType] = useState<EntryRequestPayload["entityType"]>("model");
  const [sourceUrl, setSourceUrl] = useState("");
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [receipt, setReceipt] = useState<EntryRequestReceipt | null>(null);
  const submission = useRef<{ fingerprint: string; id: string } | null>(null);
  const inFlight = useRef(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inFlight.current) return;
    const fields = {
      name: name.trim(),
      entityType,
      sourceUrl: sourceUrl.trim(),
      reason: reason.trim(),
    };
    let url: URL;
    try {
      url = new URL(fields.sourceUrl);
    } catch {
      setError(t("请填写有效的官方来源网址。", "Enter a valid official source URL."));
      return;
    }
    if (url.protocol !== "https:" || url.username || url.password) {
      setError(
        t("请填写不含登录凭据的 HTTPS 官方来源。", "Use an HTTPS source URL without credentials."),
      );
      return;
    }
    if (fields.name.length < 2) {
      setError(t("名称至少 2 个字符。", "Use at least 2 characters for the name."));
      return;
    }
    if (!userApi.configured) {
      setError(
        t(
          "提交服务未连接，填写内容已保留。",
          "The service is disconnected; your inputs are preserved.",
        ),
      );
      return;
    }
    const fingerprint = JSON.stringify(fields);
    if (submission.current?.fingerprint !== fingerprint)
      submission.current = { fingerprint, id: crypto.randomUUID() };
    inFlight.current = true;
    setBusy(true);
    setError("");
    try {
      const result = await userApi.submitEntryRequest({
        ...fields,
        requestId: submission.current.id,
      });
      setReceipt(result);
    } catch {
      setError(
        t(
          "提交未能确认，填写内容已保留。请检查连接后重试；重试不会重复创建同一请求。",
          "Submission could not be confirmed. Inputs are preserved; check the connection and retry without creating a duplicate.",
        ),
      );
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  function changeOpen(next: boolean) {
    if (busy && !next) return;
    if (next && receipt) {
      setReceipt(null);
      setName("");
      setSourceUrl("");
      setReason("");
      submission.current = null;
      setError("");
    }
    setOpen(next);
  }

  return (
    <Dialog open={open} onOpenChange={changeOpen}>
      <DialogTrigger asChild>
        <button type="button">{t("提交收录请求", "Request an entry")}</button>
      </DialogTrigger>
      <DialogContent
        className="entry-request-dialog"
        onEscapeKeyDown={busy ? (event) => event.preventDefault() : undefined}
        onInteractOutside={busy ? (event) => event.preventDefault() : undefined}
      >
        <DialogHeader>
          <DialogTitle>
            {receipt
              ? t("收录请求已收到", "Request received")
              : t("提交收录请求", "Request an entry")}
          </DialogTitle>
          <DialogDescription>
            {receipt
              ? t(
                  "系统会在 30 分钟内读取官方页面并整理出待审事实，审核通过后进入知识库。",
                  "Within 30 minutes the official page is read and its facts queued; approved facts enter the knowledge base.",
                )
              : t(
                  "填名称和官方网址即可，系统会自动读取页面。无需注册。",
                  "A name and the official URL are enough; the page is read automatically. No account required.",
                )}
          </DialogDescription>
        </DialogHeader>
        {receipt ? (
          <div className="entry-request-receipt" role="status">
            <CheckCircle2 aria-hidden="true" />
            <p>{t("请求编号", "Request ID")}</p>
            <code>{receipt.id}</code>
            <p>
              {t("状态", "Status")}：
              {
                {
                  pending: t("待审核", "Pending review"),
                  "in-review": t("处理中", "In review"),
                  resolved: t("已收录", "Resolved"),
                  rejected: t("不收录", "Rejected"),
                }[receipt.status]
              }
            </p>
            <Button type="button" onClick={() => changeOpen(false)}>
              {t("完成", "Done")}
            </Button>
          </div>
        ) : (
          <form className="entry-request-form" onSubmit={(event) => void submit(event)}>
            <fieldset disabled={busy}>
              <label htmlFor="entry-name">{t("对象名称", "Name")}</label>
              <Input
                id="entry-name"
                value={name}
                onChange={(event) => setName(event.target.value)}
                required
                minLength={2}
                maxLength={120}
                autoComplete="off"
              />
              <label htmlFor="entry-type">{t("对象类型", "Type")}</label>
              <select
                id="entry-type"
                value={entityType}
                onChange={(event) =>
                  setEntityType(event.target.value as EntryRequestPayload["entityType"])
                }
              >
                {(
                  [
                    ["model", "模型（如 GPT、Claude、Qwen）", "Model (e.g. GPT, Claude, Qwen)"],
                    [
                      "product",
                      "产品或 Agent 平台（如 Cursor、Dify）",
                      "Product or agent platform (e.g. Cursor, Dify)",
                    ],
                    [
                      "tool",
                      "开发工具、SDK 或框架（如 LangChain）",
                      "Developer tool, SDK or framework (e.g. LangChain)",
                    ],
                    ["organization", "公司或机构", "Company or lab"],
                    ["paper", "论文", "Paper"],
                    ["benchmark", "评测基准", "Benchmark"],
                    ["other", "其他", "Other"],
                  ] as const
                ).map(([value, zh, en]) => (
                  <option key={value} value={value}>
                    {t(zh, en)}
                  </option>
                ))}
              </select>
              <label htmlFor="entry-source">{t("官方来源网址", "Official source URL")}</label>
              <Input
                id="entry-source"
                type="url"
                inputMode="url"
                value={sourceUrl}
                onChange={(event) => setSourceUrl(event.target.value)}
                placeholder="https://"
                required
                maxLength={2048}
                aria-describedby="entry-source-help"
              />
              <small id="entry-source-help">
                {t(
                  "优先填写官方文档、定价页或发布公告，比首页包含更多可核对的信息。",
                  "Prefer official docs, pricing or release notes; they hold more checkable facts than a home page.",
                )}
              </small>
              <label htmlFor="entry-reason">{t("备注（可选）", "Note (optional)")}</label>
              <Textarea
                id="entry-reason"
                rows={3}
                value={reason}
                onChange={(event) => setReason(event.target.value)}
                maxLength={2000}
                placeholder={t(
                  "想重点核对的信息，比如价格、上下文长度或发布日期。",
                  "Anything to check first, such as price, context length or release date.",
                )}
              />
            </fieldset>
            {error && (
              <p role="alert" className="entry-request-error">
                {error}
              </p>
            )}
            {!userApi.configured && (
              <p role="status">
                {t(
                  "当前环境尚未连接提交服务。",
                  "Submission service is not connected in this environment.",
                )}
              </p>
            )}
            <div className="entry-request-actions">
              <Button
                type="button"
                variant="outline"
                disabled={busy}
                onClick={() => changeOpen(false)}
              >
                {t("取消", "Cancel")}
              </Button>
              <Button type="submit" disabled={busy || !userApi.configured}>
                {busy && <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />}
                {busy ? t("正在提交…", "Submitting…") : t("提交请求", "Submit request")}
              </Button>
            </div>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}
