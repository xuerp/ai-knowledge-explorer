import assert from "node:assert/strict";
import test from "node:test";

import { createServer } from "vite";

const vite = await createServer({
  server: { middlewareMode: true },
  appType: "custom",
  optimizeDeps: { noDiscovery: true },
});
const { assessReviewItem, orderReviewItems } = await vite.ssrLoadModule(
  "/src/domain/review-priority.ts",
);
const { classifyReviewLane, reviewLaneCounts } = await vite.ssrLoadModule(
  "/src/domain/review-lanes.ts",
);

test.after(async () => vite.close());

function item(overrides = {}) {
  return {
    id: "review",
    entityId: "e-gpt",
    status: "pending",
    version: 1,
    createdAt: "2026-08-20T00:00:00Z",
    claim: {
      id: "claim",
      text: { zh: "事实", en: "Fact" },
      confidence: "unverified",
      subject: "GPT",
      predicate: "has-capability",
      objectOrValue: "MCP",
    },
    evidenceIds: ["evidence"],
    evidenceItems: [
      {
        id: "evidence",
        title: { zh: "官方文档", en: "Official docs" },
        url: "https://example.com",
        publisher: "Example",
        publishedAt: "2026-08-20",
        collectedAt: "2026-08-20",
        type: "official",
        sourceExcerpt: "GPT uses MCP.",
      },
    ],
    conflictClaimIds: [],
    ...overrides,
  };
}

test("审核候选会区分批量安全、新鲜度和高风险", () => {
  const now = new Date("2026-08-22T00:00:00Z");
  const safe = assessReviewItem(item(), now);
  assert.equal(safe.risk, "standard");
  assert.equal(safe.freshness, "fresh");
  assert.equal(safe.batchSafe, true);

  const community = item({
    id: "community",
    evidenceItems: [{ ...item().evidenceItems[0], type: "community" }],
  });
  assert.equal(assessReviewItem(community, now).risk, "high");
  // 高风险候选不会被批量批准，所以不能显示“可批量”。
  assert.equal(assessReviewItem(community, now).batchSafe, false);

  const stale = item({
    id: "stale",
    createdAt: "2024-01-01T00:00:00Z",
    evidenceItems: [
      {
        ...item().evidenceItems[0],
        publishedAt: "2024-01-01",
        collectedAt: "2024-01-01",
      },
    ],
  });
  assert.equal(assessReviewItem(stale, now).freshness, "stale");
  assert.deepEqual(
    orderReviewItems([stale, community], now).map((candidate) => candidate.id),
    ["community", "stale"],
  );
});

test("审核队列按八条互斥工作通道分类", () => {
  const now = new Date("2026-08-22T00:00:00Z");
  const approved = item({
    id: "approved",
    status: "approved",
    lifecycleStatus: "current",
    publicationAction: "new",
  });
  const approvedContext = item({
    id: "approved-context",
    status: "approved",
    lifecycleStatus: "current",
    publicationAction: "new",
    claim: { ...item().claim, predicate: "context-window", objectOrValue: "1M" },
  });
  const duplicate = item({ id: "duplicate" });
  const update = item({
    id: "update",
    claim: {
      ...item().claim,
      predicate: "context-window",
      objectOrValue: "2M",
    },
    evidenceItems: [
      {
        ...item().evidenceItems[0],
        sourceExcerpt: "GPT context window 2M.",
      },
    ],
  });
  // Another capability of the same product is not an update of the first one.
  const otherCapability = item({
    id: "other-capability",
    claim: { ...item().claim, objectOrValue: "checkpoints" },
    evidenceItems: [{ ...item().evidenceItems[0], sourceExcerpt: "GPT adds checkpoints." }],
  });
  const highRisk = item({
    id: "high-risk",
    claim: {
      ...item().claim,
      predicate: "benchmark",
      objectOrValue: "90",
    },
    evidenceItems: [
      {
        ...item().evidenceItems[0],
        type: "community",
        sourceExcerpt: "GPT benchmark 90.",
      },
    ],
  });
  const invalid = item({ id: "invalid", entityId: undefined });
  const invalidHighRisk = item({
    id: "invalid-high-risk",
    entityId: undefined,
    claim: {
      ...item().claim,
      predicate: "benchmark",
      objectOrValue: "90",
    },
    evidenceItems: [
      {
        ...item().evidenceItems[0],
        type: "community",
        sourceExcerpt: "GPT benchmark 90.",
      },
    ],
  });
  const safe = item({
    id: "safe",
    claim: {
      ...item().claim,
      predicate: "capability",
      objectOrValue: "Tools",
    },
    evidenceItems: [
      {
        ...item().evidenceItems[0],
        sourceExcerpt: "GPT capability Tools.",
      },
    ],
  });

  assert.equal(classifyReviewLane(duplicate, [approved], now), "duplicate");
  assert.equal(classifyReviewLane(update, [approved, approvedContext], now), "possible-update");
  assert.equal(classifyReviewLane(otherCapability, [approved], now), "fresh-safe");
  assert.equal(classifyReviewLane(highRisk, [], now), "high-risk");
  assert.equal(classifyReviewLane(invalid, [], now), "invalid");
  assert.equal(classifyReviewLane(invalidHighRisk, [], now), "invalid");
  assert.equal(classifyReviewLane(safe, [], now), "fresh-safe");
  const anchorGap = item({
    id: "anchor-gap",
    evidenceItems: [
      {
        ...item().evidenceItems[0],
        sourceExcerpt: "Gemini 2.5 Pro deprecation and automatic routing.",
      },
    ],
  });
  assert.equal(classifyReviewLane(anchorGap, [], now), "needs-anchor");
  assert.deepEqual(
    reviewLaneCounts(
      [duplicate, update, highRisk, invalid, safe, anchorGap],
      [approved, approvedContext],
      now,
    ),
    {
      "fresh-safe": 1,
      duplicate: 1,
      "possible-update": 1,
      "high-risk": 1,
      invalid: 1,
      retired: 0,
      "needs-anchor": 1,
      stale: 0,
    },
  );
  const retiredStages = new Map([["e-gpt", "retired"]]);
  assert.equal(classifyReviewLane(safe, [], now, retiredStages), "retired");
  // Missing evidence is still reported as invalid before the retirement rule applies.
  assert.equal(classifyReviewLane(invalid, [], now, retiredStages), "invalid");
});

test("新鲜度按事实生效日期算，不按采集日期", () => {
  const now = new Date("2026-12-07T00:00:00Z");
  const evidence = {
    ...item().evidenceItems[0],
    publishedAt: "",
    collectedAt: "2026-12-05",
  };
  // A page collected this week can restate a 2025 launch.
  const oldLaunch = item({
    claim: { ...item().claim, predicate: "released-on", validFrom: "2025-11-24" },
    evidenceItems: [evidence],
  });
  assert.equal(assessReviewItem(oldLaunch, now).freshness, "stale");
  const undatedLaunch = item({
    claim: { ...item().claim, predicate: "released-on" },
    evidenceItems: [{ ...evidence, publishedAt: "2026-12-01" }],
  });
  // A dated event without its own date is not dated by the page it was read on.
  assert.equal(assessReviewItem(undatedLaunch, now).freshness, "undated");
  const undatedPrice = item({
    claim: { ...item().claim, predicate: "output-price" },
    evidenceItems: [evidence],
  });
  assert.equal(assessReviewItem(undatedPrice, now).freshness, "undated");
  const publishedPrice = item({
    claim: { ...item().claim, predicate: "output-price" },
    evidenceItems: [{ ...evidence, publishedAt: "2026-11-30" }],
  });
  assert.equal(assessReviewItem(publishedPrice, now).freshness, "fresh");
});
