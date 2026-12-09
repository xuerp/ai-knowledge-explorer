import assert from "node:assert/strict";
import test from "node:test";

import { createServer } from "vite";

const vite = await createServer({
  server: { middlewareMode: true },
  appType: "custom",
  optimizeDeps: { noDiscovery: true },
});
const {
  describeProbeFailure,
  describeSourceAction,
  failedPreflight,
  extractionFailureMessage,
  formatRolloutSummary,
  isAllowlistedSource,
  countSourcesByFilter,
  formatProbeSummary,
  needsPreflight,
  nextSourceStep,
  selectPreflightSources,
  selectRolloutSources,
  SOURCE_ACTION_BATCH_LIMIT,
} = await vite.ssrLoadModule("/src/domain/source-rollout.ts");

test.after(async () => vite.close());

function source(id, url, changes = {}) {
  return {
    id,
    title: id,
    publisher: "Official",
    url,
    effectiveFetchUrl: url,
    fallbackUrls: [],
    healthState: "unverified",
    active: true,
    fetchEnabled: false,
    fetchIntervalMinutes: 240,
    consecutiveFailures: 0,
    collectionStrategy: "unverified",
    collectionReason: "尚未验证",
    ...changes,
  };
}

test("白名单匹配允许根域名和子域名，但拒绝伪装域名", () => {
  assert.equal(
    isAllowlistedSource(source("a", "https://docs.langchain.com/a"), ["langchain.com"]),
    true,
  );
  assert.equal(
    isAllowlistedSource(source("b", "https://langchain.com/a"), ["langchain.com"]),
    true,
  );
  assert.equal(
    isAllowlistedSource(source("c", "https://langchain.com.attacker.example/a"), ["langchain.com"]),
    false,
  );
  assert.equal(
    isAllowlistedSource(
      source("fallback", "https://official.example/evidence", {
        effectiveFetchUrl: "https://docs.official.example/page.md",
        fallbackUrls: ["https://attacker.example/fallback"],
      }),
      ["official.example"],
    ),
    false,
  );
});

test("批量接入只选择经过验证、活跃、未启用且在白名单内的信源", () => {
  const selected = selectRolloutSources(
    [
      source("s-other", "https://allowed.example/other"),
      source("s-langchain-overview", "https://docs.langchain.com/overview", {
        collectionStrategy: "automatic",
      }),
      source("s-anthropic-company", "https://anthropic.com/company", {
        collectionStrategy: "automatic",
      }),
      source("s-disabled", "https://allowed.example/disabled", { active: false }),
      source("s-running", "https://allowed.example/running", { fetchEnabled: true }),
      source("s-outside", "https://outside.example/page"),
    ],
    ["langchain.com", "anthropic.com", "allowed.example"],
    2,
  );

  assert.deepEqual(
    selected.map((item) => item.id),
    ["s-langchain-overview", "s-anthropic-company"],
  );
});

test("批量接入不会把人工或未验证入口当作兜底候选", () => {
  const selected = selectRolloutSources(
    [
      source("s-openai-about", "https://openai.com/our-structure/"),
      source("s-openai-codex", "https://openai.com/index/introducing-codex/"),
      source("s-qwen-models", "https://qwenlm.ai/"),
      source("s-swebench", "https://www.swebench.com/"),
    ],
    ["openai.com", "qwenlm.ai", "swebench.com"],
  );
  assert.deepEqual(selected, []);
});

test("批量接入接受后端标记为自动的稳定机器入口", () => {
  const selected = selectRolloutSources(
    [
      source("s-qwen-models", "https://raw.githubusercontent.com/QwenLM/Qwen3/main/README.md", {
        collectionStrategy: "automatic",
      }),
      source(
        "s-swebench",
        "https://raw.githubusercontent.com/swe-bench/swe-bench.github.io/master/data/info_for_leaderboard.json",
        { collectionStrategy: "automatic" },
      ),
    ],
    ["raw.githubusercontent.com"],
  );
  assert.deepEqual(
    selected.map((item) => item.id),
    ["s-qwen-models", "s-swebench"],
  );
});

test("常见预检错误会转换为可操作的中文说明", () => {
  assert.match(describeProbeFailure("Client error '403 Forbidden'"), /拒绝云服务器访问/);
  assert.match(describeProbeFailure("Source document exceeds AI_RADAR_FETCH_MAX_BYTES."), /体积/);
  assert.match(
    describeProbeFailure("Source hostname is not in AI_RADAR_FETCH_ALLOWED_HOSTS."),
    /白名单/,
  );
});

test("熔断与手动信源会给出不同的下一步建议", () => {
  assert.match(
    describeSourceAction(
      source("redirect", "https://official.example/old", {
        healthState: "paused",
        failureKind: "redirect",
      }),
    ),
    /规范地址.*重新预检/,
  );
  assert.match(
    describeSourceAction(
      source("manual", "https://official.example/article", {
        healthState: "manual",
        collectionStrategy: "manual",
      }),
    ),
    /人工证据页.*机器信源/,
  );
});

test("批量接入汇总区分首次采集、运行中、自动重试和接入失败", () => {
  const summary = formatRolloutSummary([
    {
      source: source("collected", "https://allowed.example/collected"),
      enabled: true,
      firstCollection: "completed",
    },
    {
      source: source("running", "https://allowed.example/running"),
      enabled: true,
      firstCollection: "running",
    },
    {
      source: source("retrying", "https://allowed.example/retrying"),
      enabled: true,
      firstCollection: "scheduled",
      reason: "首次访问超时",
    },
    {
      source: source("blocked", "https://blocked.example/page"),
      enabled: false,
      reason: "连接预检失败",
    },
  ]);
  assert.match(summary, /首次采集完成 1 个/);
  assert.match(summary, /调度器正在处理 1 个/);
  assert.match(summary, /等待自动重试 1 个/);
  assert.match(summary, /接入失败保持关闭 1 个/);
  assert.match(summary, /retrying（首次访问超时）/);
  assert.match(summary, /blocked（连接预检失败）/);
});

test("抽取等待超时不显示为连接失败，并说明结果去哪里看", () => {
  for (const message of [
    "暂时无法连接服务，请重试。",
    "服务响应超时，请重试。",
    "The operation was aborted.",
  ]) {
    assert.match(extractionFailureMessage(message), /后台可能仍在抽取/);
  }
  assert.equal(
    extractionFailureMessage("Source is outside the approved extraction scope."),
    "Source is outside the approved extraction scope.",
  );
});

test("灰掉的采集按钮旁边说明下一步该做什么", () => {
  const base = {
    active: true,
    fetchEnabled: false,
    collectionStrategy: "unverified",
    lastSeenAt: null,
    autoPausedAt: null,
    recentProbePassed: false,
  };
  assert.match(nextSourceStep(base), /先点“连接预检”/);
  assert.match(nextSourceStep({ ...base, recentProbePassed: true }), /启用自动采集/);
  assert.match(nextSourceStep({ ...base, fetchEnabled: true }), /立即采集此信源/);
  assert.match(nextSourceStep({ ...base, collectionStrategy: "manual" }), /人工采集/);
  assert.match(nextSourceStep({ ...base, active: false }), /已停用/);
  assert.equal(nextSourceStep({ ...base, fetchEnabled: true, lastSeenAt: "2026-11-25" }), null);
});

test("待预检只列出允许名单内、尚未采集也没预检通过的信源", () => {
  const hosts = ["docs.mistral.ai"];
  const url = "https://docs.mistral.ai/resources/release-notes";
  assert.equal(needsPreflight(source("new", url), hosts), true);
  assert.equal(needsPreflight(source("probed", url, { lastProbeStatus: "passed" }), hosts), false);
  assert.equal(needsPreflight(source("on", url, { fetchEnabled: true }), hosts), false);
  assert.equal(needsPreflight(source("off", url, { active: false }), hosts), false);
  assert.equal(
    needsPreflight(source("manual", url, { collectionStrategy: "manual" }), hosts),
    false,
  );
  assert.equal(needsPreflight(source("elsewhere", "https://example.org/x"), hosts), false);
  // A failed preflight is not retried in bulk; it moves to the "probe failed" list.
  const failed = source("failed", url, { lastProbeStatus: "failed" });
  assert.equal(needsPreflight(failed, hosts), false);
  assert.equal(failedPreflight(failed), true);
  assert.equal(countSourcesByFilter([failed], hosts)["probe-failed"], 1);
  assert.deepEqual(selectPreflightSources([failed], hosts), []);
  // Changing the address clears the result, so the source is pending again.
  assert.equal(needsPreflight({ ...failed, lastProbeStatus: undefined }, hosts), true);
});

test("预检失败原因说清要换什么入口", () => {
  assert.match(
    describeProbeFailure("Source document contains too little readable text."),
    /几乎没有可读正文/,
  );
  assert.equal(
    describeProbeFailure(
      "Redirected to https://example.com/deprecations, which source s-dep already collects.",
    ),
    "页面已跳转到 https://example.com/deprecations，这个地址已由信源 s-dep 采集。可以停用这条，或换一个入口。",
  );
});

test("批量预检每次只取上限，总数仍可单独数出", () => {
  const hosts = ["official.example"];
  const sources = Array.from({ length: 12 }, (_, index) =>
    source(`s-${index}`, `https://official.example/${index}`),
  );
  sources.push(source("outside", "https://other.example/x"));
  const batch = selectPreflightSources(sources, hosts);
  assert.equal(batch.length, SOURCE_ACTION_BATCH_LIMIT);
  assert.equal(selectPreflightSources(sources, hosts, Number.MAX_SAFE_INTEGER).length, 12);
  assert.equal(countSourcesByFilter(sources, hosts)["needs-probe"], 12);
  assert.equal(countSourcesByFilter(sources, hosts)["outside-allowlist"], 1);
  assert.equal(countSourcesByFilter(sources, hosts).all, 13);
});

test("404 预检失败用中文说明，不再把整段英文错误原样抛出", () => {
  assert.match(
    describeProbeFailure("Client error '404 Not Found' for url 'https://example/README'"),
    /404/,
  );
  assert.match(describeProbeFailure("x".repeat(400)), /…$/);
});

test("批量预检汇总区分通过、失败和剩余", () => {
  const summary = formatProbeSummary(
    [
      { source: source("ok", "https://official.example/a"), passed: true },
      {
        source: source("bad", "https://official.example/b"),
        passed: false,
        reason: "官方地址返回 404，页面已不存在。请更换入口后再预检。",
      },
    ],
    201,
  );
  assert.match(summary, /通过 1 个，失败 1 个/);
  assert.match(summary, /还剩 201 个待预检/);
  assert.match(summary, /不会开启|还没有开启/);
});
