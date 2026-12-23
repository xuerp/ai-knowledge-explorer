import assert from "node:assert/strict";
import test from "node:test";
import { createServer } from "vite";

const vite = await createServer({
  server: { middlewareMode: true },
  appType: "custom",
  optimizeDeps: { noDiscovery: true },
});
const {
  selectBatchApprovableReviewItems,
  resolveReviewReasonCategory,
  reviewReasonChoices,
  reviewReasonCategoryLabels,
} = await vite.ssrLoadModule("/src/domain/review-decision.ts");
test.after(() => vite.close());

test("拒绝选项与历史记录分开", () => {
  assert.deepEqual(Object.keys(reviewReasonChoices), [
    "duplicate",
    "outdated",
    "low_value",
    "unsupported_evidence",
    "fact_error",
    "entity_issue",
  ]);
  assert.equal(reviewReasonCategoryLabels.conflict, "事实冲突（历史驳回）");
});
test("仅展示六种原因，旧客户端保留原始分类并单独拒绝冲突操作", () => {
  for (const [key, hint] of Object.entries(reviewReasonChoices)) {
    assert.equal(resolveReviewReasonCategory("reject", key), key);
    assert.ok(hint.length > 10);
  }
  for (const key of [
    "low_confidence",
    "retired_model",
    "conflict",
    "entity_unresolved",
    "schema_error",
  ]) {
    assert.ok(reviewReasonCategoryLabels[key]);
    assert.equal(Object.hasOwn(reviewReasonChoices, key), false);
    if (key === "conflict") assert.throws(() => resolveReviewReasonCategory("reject", key));
    else assert.equal(resolveReviewReasonCategory("reject", key), key);
  }
});
test("待核验项目不能批量批准", () => {
  const job = {
    id: "safe",
    status: "pending",
    version: 2,
    disputed: true,
    claim: { subject: "GPT", objectOrValue: "MCP" },
    conflictClaimIds: [],
    evidenceItems: [{ sourceExcerpt: "GPT uses MCP." }],
  };
  assert.deepEqual(selectBatchApprovableReviewItems([job], ["safe"]), []);
});
