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
  const inFlight = useRef(false);
  if (!research.decisionContext) return null;
  const stale = Object.values(research.citationStates ?? {}).some((state) => state !== "current");
  return (
    <div className="mb-4 flex flex-wrap items-center gap-3">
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
      {error && (
        <p role="alert" className="w-full text-sm text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}
