import type { SourceView } from "@/services/admin-api";

export type RolloutOutcome =
  | {
      source: SourceView;
      enabled: true;
      firstCollection: "completed" | "scheduled" | "running";
      reason?: string;
    }
  | { source: SourceView; enabled: false; reason: string };

const rolloutPriority = [
  "s-openai-api-changelog",
  "s-openai-models",
  "s-openai-deprecations",
  "s-google-gemini-api-changelog",
  "s-anthropic-api-release-notes",
  "s-mcp-architecture",
  "s-langchain-overview",
  "s-anthropic-company",
  "s-cursor-docs",
  "s-qwen-models",
  "s-swebench",
];

export function describeSourceAction(source: SourceView): string {
  if (source.healthState === "paused") {
    if (source.failureKind === "redirect") {
      return "更换为最终规范地址或官方 Markdown / RSS 入口，保存后重新预检；不要直接重复排队。";
    }
    if (source.failureKind === "blocked") {
      return "目标拒绝云服务器访问。寻找同厂商官方更新日志、RSS、JSON 或 GitHub Releases；找不到则保留人工采集。";
    }
    if (source.failureKind === "allowlist") {
      return "先核实入口确属官方域名，再加入后端白名单并重新预检；不要放行第三方跳转域名。";
    }
    if (source.failureKind === "content") {
      return "当前页面体积或正文结构不适合采集，请换用更小的官方机器入口。";
    }
    return "检查最近错误并更换稳定入口；修复并预检通过后再恢复采集。";
  }
  if (source.collectionStrategy === "manual") {
    return "作为人工证据页保留；由同厂商机器信源发现变化。若已有替代入口且内容重复，可停用此条。";
  }
  if (source.healthState === "retrying") {
    return "当前属于可恢复错误，系统会有限退避；若连续失败转为永久错误，将自动熔断。";
  }
  if (source.collectionStrategy === "unverified") {
    return "先完成连接预检。通过后才能启用；失败时按提示更换入口或转为人工证据。";
  }
  if (!source.fetchEnabled) {
    return "官方机器入口已登记但尚未启用，可通过批量安全接入完成预检和首次采集。";
  }
  return "入口运行正常；保留当前周期并观察快照是否真实产生变化。";
}

export function isVettedRolloutSource(source: SourceView): boolean {
  return source.collectionStrategy === "automatic";
}

export function isAllowlistedSource(source: SourceView, allowedHosts: string[]): boolean {
  const urls = [source.effectiveFetchUrl || source.url, ...(source.fallbackUrls ?? [])];
  return urls.every((url) => {
    try {
      const host = new URL(url).hostname.toLocaleLowerCase("en-US");
      return allowedHosts.some((allowed) => host === allowed || host.endsWith(`.${allowed}`));
    } catch {
      return false;
    }
  });
}

/** Sources shipped on 2026-12-02 for current model lists; listed so they are easy to preflight. */
export const RECENTLY_ADDED_SOURCE_IDS = [
  "s-mistral-release-notes",
  "s-ernie-models",
  "s-anthropic-models-overview",
  "s-google-gemini-models",
  "s-zhipu-model-overview",
  "s-minimax-models-intro",
  "s-grok-models",
  "s-grok-release-notes",
  "s-tencent-hunyuan-models",
];

/**
 * Allow-listed sources not collected yet and never probed, e.g. a source added by
 * a release. A failed probe is not retried in bulk: it is listed under "probe
 * failed" until its address is changed (which clears the result) or it is
 * probed again on its own card.
 */
export function needsPreflight(source: SourceView, allowedHosts: string[]): boolean {
  return (
    source.active &&
    !source.fetchEnabled &&
    !source.lastProbeStatus &&
    source.collectionStrategy !== "manual" &&
    isAllowlistedSource(source, allowedHosts)
  );
}

/** How many sources one click probes. A larger click would hold the only API instance too long. */
export const SOURCE_ACTION_BATCH_LIMIT = 10;

/** Uncollected sources whose last preflight failed; each needs a new address or a manual retry. */
export function failedPreflight(source: SourceView): boolean {
  return (
    source.active &&
    !source.fetchEnabled &&
    source.lastProbeStatus === "failed" &&
    source.collectionStrategy !== "manual"
  );
}

export function selectRolloutSources(
  sources: SourceView[],
  allowedHosts: string[],
  limit = SOURCE_ACTION_BATCH_LIMIT,
): SourceView[] {
  const priority = new Map(rolloutPriority.map((id, index) => [id, index]));
  return sources
    .filter(
      (source) =>
        source.active &&
        !source.fetchEnabled &&
        isVettedRolloutSource(source) &&
        isAllowlistedSource(source, allowedHosts),
    )
    .sort(
      (left, right) =>
        (priority.get(left.id) ?? Number.MAX_SAFE_INTEGER) -
          (priority.get(right.id) ?? Number.MAX_SAFE_INTEGER) ||
        left.title.localeCompare(right.title, "zh-CN"),
    )
    .slice(0, Math.max(0, limit));
}

/** Allow-listed sources still waiting for a connection check. Probe only; do not enable them. */
export function selectPreflightSources(
  sources: SourceView[],
  allowedHosts: string[],
  limit = SOURCE_ACTION_BATCH_LIMIT,
): SourceView[] {
  return sources
    .filter((source) => needsPreflight(source, allowedHosts))
    .sort((left, right) => left.title.localeCompare(right.title, "zh-CN"))
    .slice(0, Math.max(0, limit));
}

export type SourceListFilter =
  | "all"
  | "needs-action"
  | "needs-probe"
  | "probe-failed"
  | "recent"
  | "manual"
  | "allowlisted"
  | "automatic"
  | "outside-allowlist";

export function sourceMatchesFilter(
  source: SourceView,
  filter: SourceListFilter,
  allowedHosts: string[],
): boolean {
  const allowlisted = isAllowlistedSource(source, allowedHosts);
  switch (filter) {
    case "all":
      return true;
    case "needs-action":
      return source.healthState === "paused";
    case "needs-probe":
      return needsPreflight(source, allowedHosts);
    case "probe-failed":
      return failedPreflight(source);
    case "recent":
      return RECENTLY_ADDED_SOURCE_IDS.includes(source.id);
    case "manual":
      return source.collectionStrategy === "manual";
    case "allowlisted":
      return allowlisted && source.collectionStrategy !== "manual";
    case "automatic":
      return source.fetchEnabled;
    case "outside-allowlist":
      return source.active && source.collectionStrategy !== "manual" && !allowlisted;
    default:
      return false;
  }
}

export function countSourcesByFilter(
  sources: SourceView[],
  allowedHosts: string[],
): Record<SourceListFilter, number> {
  const filters: SourceListFilter[] = [
    "all",
    "needs-action",
    "needs-probe",
    "probe-failed",
    "recent",
    "manual",
    "allowlisted",
    "automatic",
    "outside-allowlist",
  ];
  return Object.fromEntries(
    filters.map((filter) => [
      filter,
      sources.filter((source) => sourceMatchesFilter(source, filter, allowedHosts)).length,
    ]),
  ) as Record<SourceListFilter, number>;
}

export function describeProbeFailure(message: string | undefined): string {
  const detail = message ?? "未返回具体原因。";
  if (/403 Forbidden/i.test(detail)) {
    return "目标官网拒绝云服务器访问，已保留为手动信源，不会继续自动重试。";
  }
  if (/not in AI_RADAR_FETCH_ALLOWED_HOSTS/i.test(detail)) {
    return "该域名尚未进入后端采集白名单，已保持关闭。";
  }
  if (/exceeds AI_RADAR_FETCH_MAX_BYTES/i.test(detail)) {
    return "页面体积超过安全采集上限，需改用更小的官方数据入口。";
  }
  if (/timed out|timeout/i.test(detail)) {
    return "目标站点响应超时，本次保持关闭，可稍后重新预检。";
  }
  if (/404/.test(detail)) {
    return "官方地址返回 404，页面已不存在。请更换入口后再预检。";
  }
  if (/too little readable text/i.test(detail)) {
    return "页面几乎没有可读正文，可能要靠脚本渲染。请换成官方 Markdown、文档页或 RSS 地址。";
  }
  const duplicate = /Redirected to (\S+), which source (\S+) already collects/.exec(detail);
  if (duplicate) {
    return `页面已跳转到 ${duplicate[1].replace(/\.$/, "")}，这个地址已由信源 ${duplicate[2].replace(/\.$/, "")} 采集。可以停用这条，或换一个入口。`;
  }
  if (/redirect/i.test(detail)) {
    return "目标地址发生了未通过安全校验的跳转，需登记规范网址。";
  }
  const compact = detail.replace(/\s+/g, " ").trim();
  return compact.length > 160 ? `${compact.slice(0, 160)}…` : compact;
}

export type ProbeOutcome =
  { source: SourceView; passed: true } | { source: SourceView; passed: false; reason: string };

export function formatProbeSummary(outcomes: ProbeOutcome[], remaining: number): string {
  const passed = outcomes.filter((outcome) => outcome.passed);
  const failed = outcomes.filter(
    (outcome): outcome is Extract<ProbeOutcome, { passed: false }> => !outcome.passed,
  );
  const failures =
    failed.length > 0
      ? ` 失败项：${failed.map((item) => `${item.source.title}（${item.reason}）`).join("；")}`
      : "";
  return `批量预检完成：检查 ${outcomes.length} 个，通过 ${passed.length} 个，失败 ${failed.length} 个。通过的还没有开启自动采集。还剩 ${remaining} 个待预检。${failures}`;
}

export function formatRolloutSummary(outcomes: RolloutOutcome[]): string {
  const enabled = outcomes.filter((outcome) => outcome.enabled);
  const failed = outcomes.filter((outcome) => !outcome.enabled);
  const collected = enabled.filter((outcome) => outcome.firstCollection === "completed");
  const running = enabled.filter((outcome) => outcome.firstCollection === "running");
  const scheduled = enabled.filter((outcome) => outcome.firstCollection === "scheduled");
  return `批量接入完成：检查 ${outcomes.length} 个，通过并启用 ${enabled.length} 个，首次采集完成 ${collected.length} 个，调度器正在处理 ${running.length} 个，等待自动重试 ${scheduled.length} 个，接入失败保持关闭 ${failed.length} 个。${
    failed.length > 0
      ? ` 失败项：${failed.map((item) => `${item.source.title}（${item.reason}）`).join("；")}`
      : ""
  }${
    scheduled.length > 0
      ? ` 自动重试项：${scheduled.map((item) => `${item.source.title}（${item.reason ?? "已安排重试"}）`).join("；")}`
      : ""
  }`;
}

/**
 * A long document can take minutes to extract; the browser and the edge proxy stop
 * waiting long before the server does. A gateway or timeout error therefore does
 * not mean extraction failed, so say where the outcome will appear instead.
 */
export function extractionFailureMessage(message: string): string {
  const gateway =
    /暂时无法连接服务|服务响应超时|后端请求超时|正在唤醒|timed out|temporarily unavailable|aborted/i;
  if (gateway.test(message)) {
    return "等待超时，后台可能仍在抽取；稍后刷新，在审核队列和自动任务记录中查看结果，不要立即重复抽取。";
  }
  return message;
}

/**
 * The admin source card disables collection and extraction until the previous step
 * is done; say which step is next instead of leaving the buttons silently grey.
 */
export function nextSourceStep(source: {
  active: boolean;
  fetchEnabled: boolean;
  collectionStrategy?: string;
  lastSeenAt?: string | null;
  autoPausedAt?: string | null;
  recentProbePassed: boolean;
}): string | null {
  if (!source.active) return "信源已停用；启用后才能采集。";
  if (source.collectionStrategy === "manual") {
    return "此信源只能人工采集：在下方快照中录入候选事实。";
  }
  if (source.autoPausedAt) return "连续失败已暂停采集；修复入口后点“立即重新排队”。";
  if (!source.fetchEnabled) {
    return source.recentProbePassed
      ? "预检已通过：点“启用自动采集”，之后可以立即采集和抽取。"
      : "下一步：先点“连接预检”，通过后才能启用自动采集。";
  }
  if (!source.lastSeenAt) return "已启用：点“立即采集此信源”，有快照后才能 AI 抽取。";
  return null;
}
