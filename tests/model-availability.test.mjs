import assert from "node:assert/strict";
import test from "node:test";

import { createServer } from "vite";

const vite = await createServer({
  server: { middlewareMode: true },
  appType: "custom",
  optimizeDeps: { noDiscovery: true },
});
const { modelAvailability } = await vite.ssrLoadModule("/src/domain/model-availability.ts");
const { describeExtractionBudget } = await vite.ssrLoadModule(
  "/src/components/admin/review/extraction-budget.ts",
);

test.after(async () => vite.close());

function model(id, release) {
  return { id, slug: id, type: "model", name: { zh: id, en: id }, release };
}

const base = { releaseId: "x", apiModelIds: [], lastVerifiedAt: "2026-10-01", accessChannels: [] };

test("已弃用模型写明能用到哪天、替代型号和来源", () => {
  const replacement = model("opus-55", { ...base, stage: "stable" });
  const entity = model("opus-45", {
    ...base,
    stage: "deprecated",
    retirementNotBefore: "2027-01-22",
    lifecycleUpdate: {
      appliedAt: "2026-12-09",
      replacementId: "opus-55",
      sourceUrl: "https://platform.claude.com/docs/en/about-claude/model-deprecations",
    },
  });
  const result = modelAvailability(
    entity,
    [entity, replacement],
    [],
    [],
    new Date("2026-12-09T10:00:00Z"),
  );
  assert.equal(result.stage, "deprecated");
  assert.equal(result.usableUntil, "2027-01-22");
  assert.equal(result.daysLeft, 44);
  assert.equal(result.replacement.id, "opus-55");
  assert.match(result.sourceUrl, /model-deprecations/);
  assert.equal(result.verifiedAt, "2026-12-09");
});

test("正式版不显示可用状态，没有下线日期时不编造", () => {
  assert.equal(modelAvailability(model("a", { ...base, stage: "stable" }), [], [], []), null);
  const retired = model("b", { ...base, stage: "retired" });
  const claims = [
    {
      id: "c",
      entityId: "b",
      predicate: "api-shutdown-record",
      sourceIds: ["s"],
      validFrom: "2026-10-23",
    },
  ];
  const evidence = [
    { id: "s", url: "https://developers.openai.com/api/docs/deprecations", type: "official" },
  ];
  const result = modelAvailability(retired, [retired], claims, evidence);
  assert.equal(result.usableUntil, undefined);
  assert.equal(result.daysLeft, undefined);
  assert.equal(result.replacement, undefined);
  assert.equal(result.sourceUrl, "https://developers.openai.com/api/docs/deprecations");
});

test("抽取预算显示已用次数和金额", () => {
  const budget = {
    budgetId: "extraction-2026-12",
    budgetMonth: "2026-12",
    currency: "CNY",
    usedCalls: 12,
    limitCalls: 300,
    chargedUnits: 3_450_000,
    limitUnits: 50_000_000,
    blocked: false,
    inFlight: false,
    refusalReason: null,
  };
  assert.equal(
    describeExtractionBudget(budget),
    "预算 extraction-2026-12（2026-12）已用 12 / 300 次，金额已用 3.45 / 50.00 CNY",
  );
  assert.match(
    describeExtractionBudget({ ...budget, refusalReason: "budget-month-expired" }),
    /已暂停/,
  );
  assert.equal(
    describeExtractionBudget({
      ...budget,
      blocked: true,
      lastCallState: "usage-out-of-bounds",
      lastErrorType: null,
    }),
    "预算 extraction-2026-12（2026-12）已用 12 / 300 次，金额已用 3.45 / 50.00 CNY · 已暂停，原因见下方运行状态 · 最近一次调用：usage-out-of-bounds",
  );
});
