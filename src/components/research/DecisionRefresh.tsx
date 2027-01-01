import { RefreshCw } from "lucide-react";
import { useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { refreshDecision } from "@/domain/decision-choice";
import { useApp } from "@/lib/app-state";
import { accountErrorMessage } from "@/services/auth-errors";
import { readAuthToken } from "@/services/auth-session";
import { userApi, type ResearchResult } from "@/services/user-api";

/**
 * Rerun a saved decision with the same requirements against the current
 * knowledge base. The new result is a new revision; this one stays unchanged.
 */
export function DecisionRefresh({ research }: { research: ResearchResult }) {
  const { t, lang } = useApp();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [original, setOriginal] = useState<Awaited<ReturnType<typeof userApi.original>>>();
  const [loading, setLoading] = useState(false);
  const inFlight = useRef(false);
  if (!research.decisionContext) return null;
  const stale = Object.values(research.citationStates ?? {}).some((state) => state !== "current");
  return (
    <div className="mb-4 flex flex-wrap items-center gap-3">
      {!!research.evidenceChanges?.length && (
        <details className="w-full min-w-0 rounded-md border p-3 text-sm [overflow-wrap:anywhere]">
          <summary className="cursor-pointer font-medium">
            {t("查看新依据", "View evidence changes")}（{research.evidenceChanges.length}）
          </summary>
          {research.evidenceChanges.map((c) => (
            <p className="mt-2" key={JSON.stringify([c.object, c.condition, c.id])}>
              {c.kind} · {c.object} · {c.condition} · {c.text || c.id}
            </p>
          ))}
        </details>
      )}
      <Button
        variant={stale ? "default" : "outline"}
        disabled={busy}
        onClick={async () => {
          if (inFlight.current) return;
          inFlight.current = true;
          setBusy(true);
          setError("");
          try {
            const next = await refreshDecision(research, lang, readAuthToken(), userApi.research);
            window.location.assign(`/research/${encodeURIComponent(next.id)}`);
          } catch (reason) {
            setError(accountErrorMessage(reason, t));
          } finally {
            inFlight.current = false;
            setBusy(false);
          }
        }}
      >
        <RefreshCw aria-hidden="true" />
        {busy
          ? t("正在重新分析…", "Reanalyzing…")
          : t("按最新知识库重新分析", "Reanalyze with the latest knowledge base")}
      </Button>
      <span className="text-xs text-muted-foreground">
        {stale
          ? t(
              "这份结果引用的资料已更新，建议重新分析。原结果会保留。",
              "Evidence cited here has changed; reanalyze. This result is kept.",
            )
          : t(
              "要求不变，用当前已审核资料再算一次；原结果会保留。",
              "Same requirements, current reviewed evidence; this result is kept.",
            )}
      </span>
      <details
        className="w-full min-w-0 text-sm [overflow-wrap:anywhere]"
        onToggle={async (e) => {
          if (!e.currentTarget.open || loading || original) return;
          setLoading(true);
          setError("");
          try {
            setOriginal(await userApi.original(readAuthToken(), research.id));
          } catch (reason) {
            setError(accountErrorMessage(reason, t));
          } finally {
            setLoading(false);
          }
        }}
      >
        <summary className="cursor-pointer text-muted-foreground">
          {t("查看原版（仅本人）", "View original (private)")}
        </summary>
        {loading && <p>{t("正在读取…", "Loading…")}</p>}
        {original && (
          <div className="mt-2 space-y-2 border-l-2 pl-3">
            <p className="font-medium">
              {new Date(original.createdAt).toLocaleString()} ·{" "}
              {original.invalid
                ? t("原依据已失效，仅供追溯", "Invalidated, for reference only")
                : t(
                    "历史版本，未发现引用失效",
                    "Historical version, no invalid citations detected",
                  )}
            </p>
            <p>{original.analysis?.headline}</p>
            <p>{original.analysis?.summary.text || original.summary}</p>
            {original.analysis?.candidates.map((c) => (
              <div key={c.entityId}>
                <strong>{c.entityId}</strong>
                {c.points.map((p, i) => (
                  <p key={i}>{p.text}</p>
                ))}
              </div>
            ))}
            {original.analysis &&
              [
                ...original.analysis.tradeoffs,
                ...original.analysis.gaps,
                ...original.analysis.firstSteps,
              ].map((p, i) => (
                <p key={i}>{[p.text, p.check, p.ifFails].filter(Boolean).join(" · ")}</p>
              ))}
            <details>
              <summary className="cursor-pointer">
                {t("原引用", "Original citations")}（{original.citations.length}）
              </summary>
              {original.citations.map(({ claim }, i) => (
                <p className="mt-2" key={i}>
                  {claim.id} · {claim.text[lang]}
                </p>
              ))}
            </details>
          </div>
        )}
      </details>
      {error && (
        <p role="alert" className="w-full text-sm text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}
