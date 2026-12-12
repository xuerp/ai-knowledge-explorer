import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

// 审核队列的操作结果只用右上角通知提示，不再弹出居中的结果弹窗。
// 其他面板（信源、运维、审计）仍通过 setOperationMessage 使用弹窗。
test("审核队列操作不触发居中结果弹窗", () => {
  const source = fs.readFileSync("src/components/admin/review/createReviewActions.ts", "utf8");
  assert.doesNotMatch(source, /setOperationMessage/);
  assert.doesNotMatch(source, /setError\((?!"")/);
});
