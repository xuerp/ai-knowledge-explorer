import assert from "node:assert/strict";
import test from "node:test";

import { createServer } from "vite";

const vite = await createServer({
  server: { middlewareMode: true },
  appType: "custom",
  optimizeDeps: { noDiscovery: true },
});
const {
  entryRequestNextStep,
  isBudgetWait,
  entryRequestProgress,
  hasOfficialPage,
  needsPerson,
  showsAutoDetail,
} = await vite.ssrLoadModule("/src/domain/entry-request-progress.ts");

test.after(async () => vite.close());

test("部分成立与证据不足保留独立结论，已有对象先核对", () => {
  for (const conclusion of ["部分成立", "证据不足"])
    assert.equal(
      entryRequestProgress(row({ kind: "verification", status: "resolved", conclusion })).label,
      conclusion,
    );
  assert.match(
    entryRequestNextStep(
      row({
        kind: "release",
        autoState: "no-evidence",
        context: { matches: [{ id: "e-existing" }] },
      }),
    ),
    /已有对象/,
  );
});

function row(overrides = {}) {
  return {
    id: "r",
    status: "pending",
    kind: "visitor",
    autoState: null,
    candidatesOpen: 0,
    candidatesApproved: 0,
    candidatesRejected: 0,
    sourceUrl: "https://example.com/model",
    autoDetail: null,
    ...overrides,
  };
}

test("收录请求只在自动处理不了时要求人工", () => {
  assert.equal(entryRequestProgress(row()).label, "等待自动处理");
  assert.equal(needsPerson(row()), false);

  const waiting = row({ status: "in-review", autoState: "candidates", candidatesOpen: 2 });
  assert.equal(entryRequestProgress(waiting).label, "已生成事实，待审核 2 条");
  assert.equal(needsPerson(waiting), false);

  assert.equal(needsPerson(row({ autoState: "skipped" })), true);
  assert.equal(needsPerson(row({ autoState: "no-evidence" })), true);
  // A failure is retried automatically, so it does not ask for a person yet.
  assert.equal(needsPerson(row({ autoState: "failed" })), false);

  const reviewed = row({ status: "in-review", autoState: "candidates", candidatesApproved: 1 });
  assert.equal(entryRequestProgress(reviewed).label, "事实已审核，待核对请求目标");
  // Facts merged or removed from the queue can never close the request on their own.
  assert.equal(needsPerson(row({ status: "in-review", autoState: "candidates" })), true);

  const closed = row({ status: "resolved", autoState: "candidates" });
  assert.equal(entryRequestProgress(closed).tone, "done");
  assert.equal(needsPerson(closed), false);
});

test("收录请求不重复显示自动处理说明，也不把后台占位地址当官方页面", () => {
  assert.equal(showsAutoDetail({ ...row(), autoState: "candidates", autoDetail: "已生成" }), false);
  assert.equal(
    showsAutoDetail({ ...row(), autoState: "skipped", autoDetail: "域名不在名单" }),
    true,
  );
  assert.equal(
    hasOfficialPage(row({ sourceUrl: "https://airadar.rainza.cn/admin/review" })),
    false,
  );
  assert.equal(hasOfficialPage(row()), true);
  assert.equal(
    entryRequestNextStep(row({ kind: "release", autoState: "no-evidence" })),
    "请核对发现页原文、对象类型和所属系列。",
  );
  assert.equal(entryRequestNextStep(row()), null);
});

test("收录请求说明真实的跳过原因和预算等待", () => {
  const skipped = row({
    autoState: "skipped",
    autoDetail: "官方页面所在域名 opencode.ai 不在采集允许名单里，需要先把它加入名单。",
  });
  assert.match(entryRequestNextStep(skipped), /opencode\.ai 不在采集允许名单里/);
  assert.match(entryRequestNextStep(skipped), /下一轮会自动重新处理/);
  const waiting = row({ autoDetail: "因模型预算暂停而等待：抽取预算的月份已过期。" });
  assert.equal(isBudgetWait(waiting), true);
  assert.equal(entryRequestProgress(waiting).label, "因模型预算暂停而等待");
  assert.equal(needsPerson(waiting), false);
  assert.equal(isBudgetWait(row()), false);
});

test("核验请求的结束状态用核验的说法", () => {
  const done = row({ kind: "verification", status: "resolved" });
  assert.equal(entryRequestProgress(done).label, "核验成立");
  assert.equal(entryRequestProgress({ ...done, status: "rejected" }).label, "无法核实");
  assert.equal(entryRequestProgress(row({ status: "resolved" })).label, "已收录");
});

test("应用产品类请求提示先选分类", async () => {
  const { needsCategory } = await vite.ssrLoadModule("/src/domain/entry-request-progress.ts");
  const product = row({ autoState: "no-evidence", entityType: "product" });
  assert.equal(needsCategory(product), true);
  assert.match(entryRequestNextStep(product), /条目分类/);
  assert.equal(needsCategory(row({ entityType: "coding" })), false);
  assert.equal(needsCategory(row({ kind: "release", entityType: "product" })), false);
});
